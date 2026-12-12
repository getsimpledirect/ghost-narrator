"""Non-interactive commands for generating and retrieving narrated audio."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO

import httpx

from .api import (
    ACTIVE,
    FAILED,
    SHA256,
    VALID_JOB,
    VALID_PROFILE,
    API,
    NarratorError,
    advertised_parameter,
    budget,
    check_http,
    has_verified_api,
    job_status,
    url,
)

DEFAULT_ENDPOINT = "http://127.0.0.1:8020"
VERIFICATION_STATES = {"pending", "passed", "failed", "unavailable", "skipped"}
PROGRESS_PHASES = (
    "queued",
    "narration",
    "synthesis",
    "verification",
    "mastering",
    "upload",
    "completed",
)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse errors can echo unrecognized positional input or option values.
        raise NarratorError(2, "Invalid arguments. Run vinci-narrator --help.")


def positive_seconds(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("Expected positive seconds")
    return number


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Write one JSON result to stdout",
    )
    common.add_argument(
        "--endpoint", default=argparse.SUPPRESS, help="Override VINCI_NARRATOR_URL"
    )
    common.add_argument(
        "--api-key-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="Read a bearer key from a private file",
    )
    common.add_argument(
        "--request-timeout",
        type=positive_seconds,
        default=argparse.SUPPRESS,
        help="Timeout for an HTTP operation in seconds (default 30)",
    )
    root = Parser(
        prog="vinci-narrator", description=__doc__, parents=[common], allow_abbrev=False
    )

    def command(group, name, help_text):
        return group.add_parser(
            name, help=help_text, parents=[common], allow_abbrev=False
        )

    def wait_options(cmd):
        cmd.add_argument(
            "--timeout",
            type=positive_seconds,
            default=3600,
            help="Polling deadline in seconds",
        )
        cmd.add_argument(
            "--poll-interval",
            type=positive_seconds,
            default=3,
            help="Seconds between status checks",
        )

    def verification_option(cmd):
        options = cmd.add_mutually_exclusive_group()
        options.add_argument(
            "--require-verification",
            action="store_true",
            default=True,
            help="Require passed transcript verification and artifact evidence (default)",
        )
        options.add_argument(
            "--allow-unverified",
            dest="require_verification",
            action="store_false",
            help="Allow completion without transcript verification or artifact evidence",
        )

    commands = root.add_subparsers(dest="command", required=True)
    command(commands, "health", "Check service readiness")
    generate = command(
        commands, "generate", "Submit exact text and optionally wait for an MP3"
    )
    text = generate.add_mutually_exclusive_group(required=True)
    text.add_argument("--text", help="Plain text")
    text.add_argument("--input", type=Path, help="UTF-8 text file")
    text.add_argument(
        "--stdin", action="store_true", help="Read UTF-8 text from standard input"
    )
    voice = generate.add_mutually_exclusive_group(required=True)
    voice.add_argument("--voice", help="Registered voice profile")
    voice.add_argument(
        "--voice-sample",
        type=Path,
        help="Authorized WAV file to register under a unique name",
    )
    generate.add_argument(
        "--job-id", type=str.lower, help="Stable request ID for a named voice"
    )
    generate.add_argument(
        "--async",
        dest="submit_only",
        action="store_true",
        help="Return a job receipt without waiting",
    )
    generate.add_argument(
        "--output", type=Path, help="Destination MP3 for blocking generation"
    )
    wait_options(generate)
    verification_option(generate)

    voices = commands.add_parser(
        "voices", help="List or manage voice profiles", allow_abbrev=False
    )
    voice_commands = voices.add_subparsers(dest="operation", required=True)
    command(voice_commands, "list", "List profiles")
    add = command(voice_commands, "add", "Register an authorized reference WAV")
    add.add_argument("profile")
    add.add_argument("--sample", type=Path, required=True)
    remove = command(
        voice_commands, "remove", "Remove a named profile after dependent jobs finish"
    )
    remove.add_argument("profile")

    jobs = commands.add_parser(
        "jobs", help="Monitor or retrieve a job", allow_abbrev=False
    )
    job_commands = jobs.add_subparsers(dest="operation", required=True)
    for name, help_text in (
        ("status", "Read the current state and available evidence"),
        ("wait", "Poll for a terminal result"),
        ("download", "Write a completed MP3 and check available artifact evidence"),
        ("cancel", "Cancel an active job on a server that supports cancellation"),
    ):
        job = command(job_commands, name, help_text)
        job.add_argument("job_id", type=str.lower)
        if name == "wait":
            wait_options(job)
            verification_option(job)
        if name == "download":
            job.add_argument("--output", type=Path, required=True)
            verification_option(job)
    return root


def validate_profile(name: str, *, named_only: bool = False) -> str:
    if not VALID_PROFILE.fullmatch(name) or not any(char.isalnum() for char in name):
        raise NarratorError(
            2,
            "Use a 1–100 character profile with letters, digits, hyphens or underscores.",
        )
    if named_only and name == "default":
        raise NarratorError(2, "The default voice is managed by the service operator.")
    return name


def validate_id(job_id: str) -> str:
    if not VALID_JOB.fullmatch(job_id):
        raise NarratorError(
            2,
            "Use a 1–200 character job ID with letters, digits, hyphens or underscores.",
        )
    return job_id


def read_source(args: argparse.Namespace) -> str:
    try:
        if args.stdin:
            if sys.stdin.isatty():
                raise NarratorError(2, "Pipe UTF-8 text to --stdin.")
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            content = stream.read(400_001)
        elif args.input is not None:
            with args.input.open("rb") as source:
                content = source.read(400_001)
        else:
            content = args.text
        if isinstance(content, bytes):
            content = content.decode("utf-8")
    except (OSError, UnicodeError):
        raise NarratorError(2, "Could not read a UTF-8 text input.") from None
    if not content.strip() or len(content) > 100_000:
        raise NarratorError(2, "Supply 1–100000 characters of nonblank text.")
    return content


async def voice_list(api: API) -> dict[str, Any]:
    body = await api.object("GET", "voices")
    profiles = body.get("profiles")
    if not isinstance(profiles, list) or any(
        not isinstance(item, str) or not VALID_PROFILE.fullmatch(item)
        for item in profiles
    ):
        raise NarratorError(8, "The service returned an invalid voice list.")
    return {"profiles": profiles, "count": len(profiles)}


async def upload(
    api: API,
    schema: dict[str, Any],
    name: str | None,
    sample: Path,
    *,
    temporary_job_id: str | None = None,
) -> tuple[str, str | None]:
    if sample.suffix.lower() != ".wav":
        raise NarratorError(2, "Choose an authorized WAV file.")
    path = "voices/upload"
    params = {}
    if temporary_job_id is not None:
        path = f"voices/temporary/{temporary_job_id}"
    else:
        params["name"] = name
    if temporary_job_id is None and advertised_parameter(
        schema, "/voices/upload", "post", "overwrite"
    ):
        params["overwrite"] = "false"
    elif temporary_job_id is None and name in (await voice_list(api))["profiles"]:
        raise NarratorError(2, "That voice exists. Choose a new profile name.")
    try:
        with sample.open("rb") as recording:
            # Multipart filenames can reach server logs. Use a fixed basename.
            response = await api.object(
                "POST",
                path,
                params=params,
                files={"file": ("reference.wav", recording, "audio/wav")},
            )
    except OSError:
        raise NarratorError(2, "Could not read the WAV file.") from None
    profile = response.get("profile")
    if (
        not isinstance(profile, str)
        or response.get("status") != "created"
        or (
            temporary_job_id is not None
            and not re.fullmatch(f"narrator-tmp-{temporary_job_id}-[0-9a-f]{{32}}", profile)
        )
        or (temporary_job_id is None and profile != name)
    ):
        raise NarratorError(8, "The service did not confirm the voice upload.")
    identity = response.get("voice_reference_id")
    if identity is not None and (
        not isinstance(identity, str) or not VALID_PROFILE.fullmatch(identity)
    ):
        raise NarratorError(8, "The service returned an invalid voice reference ID.")
    if temporary_job_id is not None and identity is None:
        raise NarratorError(8, "The service did not identify the temporary voice reference.")
    return profile, identity


def verification(body: dict[str, Any]) -> dict[str, Any]:
    data = body.get("verification")
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("status"), str)
        or data["status"] not in VERIFICATION_STATES
    ):
        return {"status": "unavailable"}
    result = {"status": data["status"]}
    if data.get("mode") in ("verified", "unverified"):
        result["mode"] = data["mode"]
    for field in ("word_error_rate", "wer_threshold", "checked_segments"):
        value = data.get(field)
        if type(value) in (int, float) and math.isfinite(value):
            result[field] = value
    for field in ("regenerated_segments", "failed_segments"):
        value = data.get(field)
        if isinstance(value, list) and all(
            type(item) is int and item >= 0 for item in value
        ):
            result[field] = value
    return result


def artifact(body: dict[str, Any], job_id: str) -> dict[str, Any] | None:
    data = body.get("artifact")
    if data is None:
        return None
    route = f"/tts/download/{job_id}"
    if not isinstance(data, dict):
        raise NarratorError(8, "The service returned malformed artifact metadata.")
    checksum = data.get("sha256")
    size = data.get("size_bytes")
    if (
        data.get("format") != "mp3"
        or data.get("download_url") not in (route, route[1:])
        or type(size) is not int
        or size <= 0
        or not isinstance(checksum, str)
        or not SHA256.fullmatch(checksum)
    ):
        raise NarratorError(8, "The service returned invalid MP3 artifact evidence.")
    return {
        "format": "mp3",
        "size_bytes": size,
        "sha256": checksum.lower(),
        "download_url": route,
    }


def status_result(body: dict[str, Any], job_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "job_id": job_id,
        "status": job_status(body, job_id),
        "verification": verification(body),
    }
    for field in ("voice_profile", "voice_reference_id", "error_code"):
        value = body.get(field)
        if isinstance(value, str) and VALID_PROFILE.fullmatch(value):
            result[field] = value
    digest = body.get("input_sha256")
    if isinstance(digest, str) and SHA256.fullmatch(digest):
        result["input_sha256"] = digest.lower()
    for field in ("processing_seconds", "audio_duration_seconds", "duration_seconds"):
        value = body.get(field)
        if type(value) in (int, float) and math.isfinite(value):
            result[field] = value
    progress = body.get("progress")
    if isinstance(progress, dict) and progress.get("phase") in PROGRESS_PHASES:
        result["progress"] = {"phase": progress["phase"]}
        for field in ("segments_completed", "segments_total"):
            value = progress.get(field)
            if type(value) is int and value >= 0:
                result["progress"][field] = value
    proof = artifact(body, job_id)
    if proof is not None:
        result["artifact"] = proof
    return result


def require_completion(result: dict[str, Any], required: bool) -> None:
    if result["status"] != "completed":
        if (
            required
            and result["status"] == "failed"
            and (
                result["verification"]["status"] == "failed"
                or result.get("error_code")
                in {"VERIFICATION_FAILED", "VERIFICATION_UNAVAILABLE"}
            )
        ):
            raise NarratorError(
                7, "Required transcript verification did not pass.", **result
            )
        raise NarratorError(6, "The job did not complete.", **result)
    if required and (
        result["verification"].get("status") != "passed"
        or result["verification"].get("mode") != "verified"
    ):
        raise NarratorError(
            7, "Required transcript verification did not pass.", **result
        )
    if required and "artifact" not in result:
        raise NarratorError(
            7, "The service did not provide the required artifact checksum.", **result
        )


async def wait(
    api: API, job_id: str, timeout: float, interval: float, required: bool
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    previous = None
    while True:
        result = status_result(await api.status(job_id, deadline), job_id)
        budget(deadline, interval)
        if result["status"] not in ACTIVE:
            require_completion(result, required)
            return result
        if result["status"] != previous:
            previous = result["status"]
            print(f"Job {job_id} is {previous}.", file=sys.stderr)
        await asyncio.sleep(budget(deadline, interval))


def check_destination(output: Path) -> None:
    if output.suffix.lower() != ".mp3" or not output.parent.is_dir():
        raise NarratorError(9, "Choose an MP3 path in an existing directory.")
    if os.path.lexists(output):
        raise NarratorError(9, "The output path already exists. Choose a new MP3 path.")


async def stream_audio(
    api: API, path: str, stream: BinaryIO, expected_size: int | None
) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    async with api.client.stream(
        "GET", path, headers=api.headers(), timeout=api.request_timeout
    ) as response:
        check_http(response)
        media_type = response.headers.get("content-type", "").split(";")[0].strip()
        if media_type.lower() != "audio/mpeg":
            raise NarratorError(
                8, "The download response is missing the MP3 content type."
            )
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if expected_size is not None and size > expected_size:
                raise NarratorError(
                    7, "The download exceeds the reported artifact size."
                )
            digest.update(chunk)
            stream.write(chunk)
    return size, digest.hexdigest()


async def download(
    api: API, result: dict[str, Any], output: Path, required: bool
) -> dict[str, Any]:
    require_completion(result, required)
    check_destination(output)
    job_id = result["job_id"]
    proof = result.get("artifact")
    path = proof["download_url"][1:] if proof else f"tts/download/{job_id}"
    staging: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output.parent, prefix=".narrator-", delete=False
        ) as stream:
            staging = Path(stream.name)
            size, checksum = await asyncio.wait_for(
                stream_audio(api, path, stream, proof["size_bytes"] if proof else None),
                timeout=api.request_timeout,
            )
        if size == 0:
            raise NarratorError(8, "The MP3 download was empty.")
        if proof and (size != proof["size_bytes"] or checksum != proof["sha256"]):
            raise NarratorError(
                7, "The download does not match the reported artifact size or SHA-256."
            )
        # Publish checked bytes atomically and refuse to overwrite an existing file.
        os.link(staging, output)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise NarratorError(
            5, "The download timed out. Retry jobs download for this job."
        ) from None
    except httpx.HTTPError:
        raise NarratorError(
            4, "The download failed. Retry jobs download for this job."
        ) from None
    except OSError:
        raise NarratorError(
            9, "Could not write the MP3 to the requested output path."
        ) from None
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
    return {
        **result,
        "output": str(output),
        "sha256": checksum,
        "size_bytes": size,
        "checksum_verified": proof is not None,
    }


async def generate(api: API, args: argparse.Namespace) -> dict[str, Any]:
    if args.submit_only == (args.output is not None):
        raise NarratorError(
            2, "Supply --output for blocking generation or --async for a receipt."
        )
    if args.voice_sample is not None and args.job_id is not None:
        raise NarratorError(2, "Use a registered voice with a stable --job-id.")
    if args.output is not None:
        check_destination(args.output)
    source = read_source(args)
    job_id = validate_id(args.job_id) if args.job_id else uuid.uuid4().hex
    temporary = args.voice_sample is not None
    profile = None if temporary else validate_profile(args.voice)
    api.headers()
    schema = await api.openapi()
    modern = has_verified_api(schema)
    if not modern and (
        profile != "default" or args.require_verification or args.job_id is not None
    ):
        raise NarratorError(
            8,
            "This service revision supports only the default synthesis voice with no verification receipt or safe caller-supplied job ID.",
        )
    if not modern:
        print(
            "The server supports exact text. Verification evidence is unavailable on this revision.",
            file=sys.stderr,
        )
    temporary_route = schema["paths"].get("/voices/temporary/{job_id}")
    if temporary and (
        not isinstance(temporary_route, dict)
        or not isinstance(temporary_route.get("post"), dict)
    ):
        raise NarratorError(
            8, "This service does not support one-job voice uploads. Use a registered voice."
        )

    args._interrupt_context = {"job_id": job_id}
    if temporary:
        args._interrupt_context["temporary_voice"] = True
    if profile is not None:
        args._interrupt_context["voice_profile"] = profile
    try:
        reference_id = None
        if temporary:
            profile, reference_id = await upload(
                api, schema, None, args.voice_sample, temporary_job_id=job_id
            )
            args._interrupt_context["voice_profile"] = profile
        payload = {
            "job_id": job_id,
            "text": source,
            "voice_profile": profile,
            "preserve_source_wording": True,
        }
        if modern:
            payload["verification_mode"] = (
                "verified" if args.require_verification else "unverified"
            )
        if temporary:
            payload["temporary_voice"] = True
        response = await api.object("POST", "tts/generate", json=payload)
        state = job_status(response, job_id)
        if state in FAILED:
            raise NarratorError(
                6, "The service returned a failed or cancelled job.", status=state
            )
        if args.submit_only:
            return {
                "job_id": job_id,
                "status": state,
                "accepted": True,
                "voice_profile": profile,
                "verification_requested": args.require_verification,
                **(
                    {"voice_reference_id": reference_id}
                    if reference_id is not None
                    else {}
                ),
            }
        print(
            f"Service accepted job {job_id} using profile {profile}.", file=sys.stderr
        )
        result = await wait(
            api,
            job_id,
            args.timeout,
            args.poll_interval,
            args.require_verification,
        )
        if modern and (
            result.get("input_sha256")
            != hashlib.sha256(source.encode("utf-8")).hexdigest()
            or result.get("voice_profile") != profile
            or (
                reference_id is not None
                and result.get("voice_reference_id") != reference_id
            )
        ):
            raise NarratorError(
                7,
                "The completed job evidence does not match the submitted input or voice.",
            )
        return await download(api, result, args.output, args.require_verification)
    except NarratorError as exc:
        exc.context.setdefault("job_id", job_id)
        if profile is not None:
            exc.context.setdefault("voice_profile", profile)
        if temporary:
            exc.context.setdefault("temporary_voice", True)
        raise


async def perform(api: API, args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "health":
        health = await api.object("GET", "health/ready", private=False, accepted=(503,))
        if type(health.get("ready")) is not bool:
            raise NarratorError(
                8, "The service returned an invalid readiness response."
            )
        result = {"ready": health["ready"]}
        if type(health.get("voice_available")) is bool:
            result["voice_available"] = health["voice_available"]
        if not health["ready"]:
            raise NarratorError(
                4,
                "The service is not ready. Check model, voice and Redis readiness.",
                **result,
            )
        return result
    if args.command == "generate":
        return await generate(api, args)
    if args.command == "voices":
        if args.operation == "list":
            return await voice_list(api)
        name = validate_profile(args.profile, named_only=True)
        if args.operation == "add":
            api.headers()
            _, identity = await upload(api, await api.openapi(), name, args.sample)
            return {
                "profile": name,
                "status": "created",
                **({"voice_reference_id": identity} if identity is not None else {}),
            }
        response = await api.object("DELETE", f"voices/{name}")
        if response.get("profile") != name or response.get("status") != "deleted":
            raise NarratorError(8, "The service did not confirm voice removal.")
        return {"profile": name, "status": "deleted"}

    job_id = validate_id(args.job_id)
    args._interrupt_context = {"job_id": job_id}
    try:
        if args.operation == "wait":
            return await wait(
                api, job_id, args.timeout, args.poll_interval, args.require_verification
            )
        if args.operation == "cancel":
            api.headers()
            if not advertised_parameter(
                await api.openapi(), "/tts/{job_id}", "delete", "cancel_only"
            ):
                raise NarratorError(
                    8,
                    "This service revision does not advertise non-destructive cancellation.",
                )
            response = await api.object(
                "DELETE", f"tts/{job_id}", params={"cancel_only": "true"}
            )
            if job_status(response, job_id) != "cancelled":
                raise NarratorError(
                    8, "The service did not confirm cancellation. Check the job status."
                )
            return {"job_id": job_id, "status": "cancelled"}
        result = status_result(await api.status(job_id), job_id)
        if args.operation == "download":
            return await download(api, result, args.output, args.require_verification)
        if result["status"] in FAILED:
            raise NarratorError(6, "The job failed or was cancelled.", **result)
        return result
    except NarratorError as exc:
        exc.context.setdefault("job_id", job_id)
        raise


def get_token(args: argparse.Namespace) -> str:
    if args.command == "health":
        return ""
    token_file = getattr(args, "api_key_file", None)
    try:
        if token_file is None:
            token = os.getenv("VINCI_NARRATOR_API_KEY", "")
        else:
            with token_file.open(encoding="ascii") as handle:
                token = handle.read(8193).strip()
    except (OSError, UnicodeError):
        raise NarratorError(3, "Could not read the API key file.") from None
    if len(token) > 8192 or any(not (33 <= ord(char) <= 126) for char in token):
        raise NarratorError(3, "Use a valid single-line API key.")
    return token


async def run_command(
    args: argparse.Namespace, endpoint: str, transport: httpx.AsyncBaseTransport | None
) -> dict[str, Any]:
    async with httpx.AsyncClient(
        base_url=url(endpoint),
        transport=transport,
        follow_redirects=False,
        trust_env=False,
    ) as http:
        api = API(http, get_token(args), getattr(args, "request_timeout", 30))
        return await perform(api, args)


def main(
    argv: list[str] | None = None, *, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    json_mode = "--json" in argv
    args: argparse.Namespace | None = None
    try:
        args = parser().parse_args(argv)
        endpoint = getattr(
            args, "endpoint", os.getenv("VINCI_NARRATOR_URL", DEFAULT_ENDPOINT)
        )
        result = asyncio.run(run_command(args, endpoint, transport))
    except httpx.InvalidURL:
        error = NarratorError(2, "Use a valid service endpoint.")
    except KeyboardInterrupt:
        error = NarratorError(
            130,
            "Interrupted. Check the existing job before submitting again.",
            **getattr(args, "_interrupt_context", {}),
        )
    except NarratorError as exc:
        error = exc
    else:
        print(json.dumps(result, indent=None if json_mode else 2, allow_nan=False))
        return 0
    if json_mode:
        print(
            json.dumps(
                {"error": {"code": error.code, "message": str(error)}, **error.context},
                allow_nan=False,
            )
        )
    context = ""
    if "job_id" in error.context:
        context = f" Job ID {error.context['job_id']}."
    if error.context.get("voice_profile", "").startswith("narrator-tmp-"):
        context += f" Temporary profile {error.context['voice_profile']}."
    if error.context.get("temporary_voice"):
        context += " Check the job before retrying. The service keeps a temporary WAV while its job is unconfirmed or active."
    print(str(error) + context, file=sys.stderr)
    return error.code
