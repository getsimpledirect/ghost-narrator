import asyncio
import hashlib
import io
import json
import signal

import httpx
import pytest

from vinci_narrator.cli import main

AUDIO = b"ID3test audio"
TEXT = "First line.\r\n\r\nLast line. "
DEFAULT_ID = "founder-reality-1"


def schema(modern=True, temporary=True):
    properties = {"preserve_source_wording": {}, "voice_profile": {}}
    if modern:
        properties["verification_mode"] = {"enum": ["verified", "unverified"]}
    return {
        "paths": {
            "/tts/generate": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/GenerateRequest"
                                },
                            }
                        }
                    },
                },
            },
            "/voices/upload": {
                "post": {
                    "parameters": (
                        [{"in": "query", "name": "overwrite"}] if modern else []
                    )
                }
            },
            **({"/voices/temporary/{job_id}": {"post": {}}} if temporary else {}),
            "/tts/{job_id}": {
                "delete": {
                    "parameters": (
                        [{"in": "query", "name": "cancel_only"}] if modern else []
                    )
                }
            },
        },
        "components": {"schemas": {"GenerateRequest": {"properties": properties}}},
    }


def evidence(job_id=DEFAULT_ID, voice="george"):
    return {
        "job_id": job_id,
        "status": "completed",
        "voice_profile": voice,
        "input_sha256": hashlib.sha256(TEXT.encode()).hexdigest(),
        "voice_reference_id": "voice-digest",
        "verification": {
            "mode": "verified",
            "status": "passed",
            "checked_segments": 2,
            "regenerated_segments": [1],
            "failed_segments": [],
        },
        "artifact": {
            "format": "mp3",
            "size_bytes": len(AUDIO),
            "sha256": hashlib.sha256(AUDIO).hexdigest(),
            "download_url": f"/tts/download/{job_id}",
        },
    }


@pytest.fixture
def cli(monkeypatch, capsys):
    monkeypatch.setenv("VINCI_NARRATOR_API_KEY", "test-token")
    monkeypatch.delenv("VINCI_NARRATOR_URL", raising=False)

    def run(args, handler):
        result = main([*args, "--json"], transport=httpx.MockTransport(handler))
        captured = capsys.readouterr()
        assert captured.out.count("\n") == 1
        return result, json.loads(captured.out), captured.err

    return run


def no_http(request):
    raise AssertionError(f"Unexpected {request.method} {request.url.path}")


def test_help(capsys):
    with pytest.raises(SystemExit) as result:
        main(["--help"])
    assert result.value.code == 0
    assert "generate" in capsys.readouterr().out


@pytest.mark.parametrize(
    "args",
    [
        ["generate", "--voice", "george", "--text", "text"],
        [
            "generate",
            "--voice",
            "george",
            "--text",
            "text",
            "--async",
            "--output",
            "file.mp3",
        ],
        ["generate", "--voice", "george", "--text", "text", "--stdin", "--async"],
        ["generate", "--voice", "george", "--text", "   ", "--async"],
        ["jobs", "wait", "bad/id", "--timeout", "1"],
        ["jobs", "wait", "valid", "--timeout", "NaN"],
        ["voices", "remove", "default"],
    ],
)
def test_invalid_arguments_are_json(cli, args):
    rc, data, _ = cli(args, no_http)
    assert rc == data["error"]["code"] == 2


def test_endpoint_environment_flag_and_public_readiness(cli, monkeypatch):
    monkeypatch.setenv("VINCI_NARRATOR_URL", "https://narrator.example.invalid/api")

    def health(request):
        assert request.url == "https://narrator.example.invalid/api/health/ready"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"ready": True, "voice_available": False})

    assert cli(["health"], health)[:2] == (0, {"ready": True, "voice_available": False})

    def override(request):
        assert request.url == "http://127.0.0.1:18020/health/ready"
        return httpx.Response(503, json={"ready": False})

    rc, data, _ = cli(["--endpoint", "http://127.0.0.1:18020", "health"], override)
    assert rc == 4 and data["ready"] is False
    assert cli(["health", "--endpoint", "http://remote.invalid"], no_http)[0] == 2


def test_missing_and_invalid_credentials(cli, monkeypatch, tmp_path):
    monkeypatch.delenv("VINCI_NARRATOR_API_KEY")
    assert cli(["voices", "list"], no_http)[0] == 3
    key = tmp_path / "key"
    key.write_text("file-key\n")

    def rejected(request):
        assert request.headers["authorization"] == "Bearer file-key"
        return httpx.Response(401, json={"detail": "file-key"})

    rc, data, err = cli(["voices", "list", "--api-key-file", str(key)], rejected)
    assert rc == 3 and data["http_status"] == 401
    assert "file-key" not in json.dumps(data) + err


def test_voice_selection_and_upload(cli, tmp_path):
    sample = tmp_path / "private filename.wav"
    sample.write_bytes(b"RIFF")
    seen = []

    def handle(request):
        seen.append(request.url.path)
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=schema())
        if request.url.path == "/voices":
            return httpx.Response(
                200, json={"profiles": ["default", "george"], "count": 2}
            )
        assert request.url.path == "/voices/upload"
        assert request.url.params["name"] == "george"
        assert request.url.params["overwrite"] == "false"
        assert b'filename="reference.wav"' in request.content
        assert b"private filename" not in request.content
        return httpx.Response(
            201,
            json={
                "profile": "george",
                "status": "created",
                "voice_reference_id": "voice-digest",
            },
        )

    assert cli(["voices", "list"], handle)[1]["profiles"] == ["default", "george"]
    assert (
        cli(["voices", "add", "george", "--sample", str(sample)], handle)[1][
            "voice_reference_id"
        ]
        == "voice-digest"
    )
    assert seen == ["/voices", "/openapi.json", "/voices/upload"]


def test_legacy_add_cannot_overwrite_known_voice(cli, tmp_path):
    sample = tmp_path / "reference.wav"
    sample.write_bytes(b"RIFF")

    def handle(request):
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=schema(modern=False))
        assert request.url.path == "/voices"
        return httpx.Response(200, json={"profiles": ["george"]})

    assert cli(["voices", "add", "george", "--sample", str(sample)], handle)[0] == 2


@pytest.mark.parametrize("source_type", ["text", "input", "stdin"])
def test_async_exact_bytes_with_exactly_one_submit(
    cli, monkeypatch, tmp_path, source_type
):
    source_path = tmp_path / "input.txt"
    source_path.write_bytes(TEXT.encode())
    monkeypatch.setattr("sys.stdin", io.StringIO(TEXT))
    source_arg = {
        "text": ["--text", TEXT],
        "input": ["--input", str(source_path)],
        "stdin": ["--stdin"],
    }[source_type]
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=schema())
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer test-token"
        payload = json.loads(request.content)
        assert payload == {
            "job_id": DEFAULT_ID,
            "text": TEXT,
            "voice_profile": "george",
            "preserve_source_wording": True,
            "verification_mode": "verified",
        }
        return httpx.Response(202, json={"job_id": DEFAULT_ID, "status": "queued"})

    rc, result, err = cli(
        [
            "generate",
            "--voice",
            "george",
            *source_arg,
            "--async",
            "--job-id",
            DEFAULT_ID,
        ],
        handle,
    )
    assert rc == 0 and result["accepted"] and result["status"] == "queued"
    assert result["job_id"] == DEFAULT_ID and "artifact" not in result
    assert TEXT not in err
    assert calls == ["/openapi.json", "/tts/generate"]


def test_blocking_temporary_voice_is_bound_to_one_job_and_mp3_is_verified(cli, tmp_path):
    output = tmp_path / "article.mp3"
    sample = tmp_path / "reference.wav"
    sample.write_bytes(b"RIFF")
    generation = {}
    states = iter(("processing", "completed"))

    def handle(request):
        path = request.url.path
        if path == "/openapi.json":
            return httpx.Response(200, json=schema())
        if path.startswith("/voices/temporary/"):
            assert request.method == "POST"
            generation["job"] = path.rsplit("/", 1)[-1]
            profile = f"narrator-tmp-{generation['job']}-{'a' * 32}"
            generation["voice"] = profile
            return httpx.Response(
                201,
                json={
                    "profile": profile,
                    "status": "created",
                    "voice_reference_id": "voice-digest",
                },
            )
        if path == "/tts/generate":
            payload = json.loads(request.content)
            assert payload["voice_profile"] == generation["voice"]
            assert payload["text"] == TEXT
            assert payload["temporary_voice"] is True
            assert payload["job_id"] == generation["job"]
            return httpx.Response(
                202, json={"job_id": generation["job"], "status": "queued"}
            )
        if path == f"/tts/status/{generation['job']}":
            state = next(states)
            if state == "processing":
                return httpx.Response(
                    200, json={"status": state, "job_id": generation["job"]}
                )
            return httpx.Response(
                200, json=evidence(generation["job"], generation["voice"])
            )
        assert path == f"/tts/download/{generation['job']}" and request.method == "GET"
        return httpx.Response(
            200, content=AUDIO, headers={"content-type": "audio/mpeg"}
        )

    rc, data, err = cli(
        [
            "generate",
            "--voice-sample",
            str(sample),
            "--text",
            TEXT,
            "--output",
            str(output),
            "--poll-interval",
            "0.001",
        ],
        handle,
    )
    assert rc == 0 and output.read_bytes() == AUDIO
    assert data["checksum_verified"] and data["verification"]["status"] == "passed"
    assert data["voice_profile"] == generation["voice"]
    assert "processing" in err and "test-token" not in err


def test_temporary_voice_requires_supported_upload_and_preserves_uncertain_job(cli, tmp_path):
    sample = tmp_path / "reference.wav"
    sample.write_bytes(b"RIFF")
    args = ["generate", "--voice-sample", str(sample), "--text", TEXT, "--async"]

    def earlier(request):
        assert request.url.path == "/openapi.json"
        return httpx.Response(200, json=schema(temporary=False))

    assert cli(args, earlier)[0] == 8

    calls = []

    def uncertain(request):
        path = request.url.path
        calls.append((request.method, path))
        if path == "/openapi.json":
            return httpx.Response(200, json=schema())
        if path.startswith("/voices/temporary/"):
            voice = f"narrator-tmp-{path.rsplit('/', 1)[-1]}-{'a' * 32}"
            return httpx.Response(
                201,
                json={
                    "profile": voice,
                    "status": "created",
                    "voice_reference_id": "voice-digest",
                },
            )
        assert path == "/tts/generate"
        raise httpx.ReadTimeout("uncertain submission", request=request)

    rc, data, stderr = cli(args, uncertain)
    assert rc == 5 and data["temporary_voice"] is True
    assert data["voice_profile"] == f"narrator-tmp-{data['job_id']}-{'a' * 32}"
    assert "unconfirmed or active" in stderr
    assert calls == [
        ("GET", "/openapi.json"),
        ("POST", f"/voices/temporary/{data['job_id']}"),
        ("POST", "/tts/generate"),
    ]


def test_baseline_reports_missing_named_voice_and_verification(cli):
    def handle(request):
        assert request.url.path == "/openapi.json"
        return httpx.Response(200, json=schema(modern=False))

    assert (
        cli(["generate", "--voice", "george", "--text", TEXT, "--async"], handle)[0]
        == 8
    )
    assert (
        cli(
            [
                "generate",
                "--voice",
                "default",
                "--text",
                TEXT,
                "--async",
                "--require-verification",
            ],
            handle,
        )[0]
        == 8
    )


def test_legacy_default_generation_without_artifact_metadata(cli, tmp_path):
    output = tmp_path / "legacy.mp3"
    queued = {}

    def handle(request):
        path = request.url.path
        if path == "/openapi.json":
            return httpx.Response(200, json=schema(modern=False))
        if path == "/tts/generate":
            payload = json.loads(request.content)
            assert (
                "verification_mode" not in payload
                and payload["preserve_source_wording"] is True
            )
            queued["id"] = payload["job_id"]
            return httpx.Response(
                202, json={"status": "queued", "job_id": queued["id"]}
            )
        if path == f"/tts/status/{queued['id']}":
            return httpx.Response(
                200, json={"status": "completed", "job_id": queued["id"]}
            )
        assert path == f"/tts/download/{queued['id']}"
        return httpx.Response(
            200, content=AUDIO, headers={"content-type": "audio/mpeg"}
        )

    args = ["generate", "--voice", "default", "--text", TEXT, "--output", str(output)]
    assert cli(args, handle)[0] == 8
    assert not output.exists()
    rc, data, err = cli([*args, "--allow-unverified"], handle)
    assert rc == 0 and output.read_bytes() == AUDIO
    assert (
        data["checksum_verified"] is False
        and data["verification"]["status"] == "unavailable"
    )
    assert "Verification evidence is unavailable" in err


def test_one_submit_on_transport_failure(cli):
    calls = []

    def handle(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=schema())
        raise httpx.ReadTimeout("secret diagnostic", request=request)

    rc, data, err = cli(
        [
            "generate",
            "--voice",
            "george",
            "--text",
            TEXT,
            "--job-id",
            DEFAULT_ID,
            "--async",
        ],
        handle,
    )
    assert calls == ["GET", "POST"]
    assert rc == 5 and data["job_id"] == DEFAULT_ID and "secret diagnostic" not in err


def test_wait_times_out_with_job_id(cli):
    def handle(request):
        return httpx.Response(200, json={"status": "queued", "job_id": DEFAULT_ID})

    rc, data, _ = cli(["jobs", "wait", DEFAULT_ID, "--timeout", "0.01"], handle)
    assert rc == 5 and data["job_id"] == DEFAULT_ID


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_failed_and_cancelled_jobs(cli, state):
    def handle(request):
        return httpx.Response(
            200,
            json={
                "job_id": DEFAULT_ID,
                "status": state,
                "error": TEXT,
                "input_text": TEXT,
                "error_code": "GPU_BUSY",
            },
        )

    rc, data, err = cli(["jobs", "wait", DEFAULT_ID], handle)
    assert rc == 6 and data["status"] == state and data["error_code"] == "GPU_BUSY"
    assert "input_text" not in data and "First line" not in json.dumps(data) + err


@pytest.mark.parametrize(
    "change, expected",
    [
        ("checksum", 7),
        ("size", 7),
        ("verification", 7),
        ("missing-checksum", 7),
        ("remote-url", 8),
        ("not-mp3", 8),
    ],
)
def test_invalid_artifact_never_publishes_an_output(cli, tmp_path, change, expected):
    body = evidence()
    if change == "verification":
        body["verification"]["status"] = "unavailable"
    elif change == "checksum":
        body["artifact"]["sha256"] = "0" * 64
    elif change == "size":
        body["artifact"]["size_bytes"] += 1
    elif change == "missing-checksum":
        body.pop("artifact")
    elif change == "remote-url":
        body["artifact"]["download_url"] = "https://wrong.invalid/download"

    def handle(request):
        if request.url.path.startswith("/tts/status/"):
            return httpx.Response(200, json=body)
        assert request.url.path == f"/tts/download/{DEFAULT_ID}" and change in {
            "checksum",
            "size",
            "not-mp3",
        }
        content_type = "text/html" if change == "not-mp3" else "audio/mpeg"
        return httpx.Response(
            200, content=AUDIO, headers={"content-type": content_type}
        )

    output = tmp_path / "result.mp3"
    rc, _, _ = cli(
        [
            "jobs",
            "download",
            DEFAULT_ID,
            "--output",
            str(output),
        ],
        handle,
    )
    assert rc == expected and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("operation", ["wait", "download"])
def test_job_completion_requires_evidence_unless_explicitly_allowed(
    cli, tmp_path, operation
):
    body = {"job_id": DEFAULT_ID, "status": "completed"}
    output = tmp_path / "unverified.mp3"

    def handle(request):
        if request.url.path == f"/tts/status/{DEFAULT_ID}":
            return httpx.Response(200, json=body)
        assert request.url.path == f"/tts/download/{DEFAULT_ID}"
        return httpx.Response(
            200, content=AUDIO, headers={"content-type": "audio/mpeg"}
        )

    args = ["jobs", operation, DEFAULT_ID]
    if operation == "download":
        args.extend(("--output", str(output)))
    assert cli(args, handle)[0] == 7
    assert not output.exists()
    rc, data, _ = cli([*args, "--allow-unverified"], handle)
    assert rc == 0 and data["verification"]["status"] == "unavailable"
    if operation == "download":
        assert output.read_bytes() == AUDIO and not data["checksum_verified"]


def test_download_never_overwrites_existing_file(cli, tmp_path):
    output = tmp_path / "existing.mp3"
    output.write_bytes(b"previous")
    assert (
        cli(
            ["generate", "--voice", "george", "--text", TEXT, "--output", str(output)],
            no_http,
        )[0]
        == 9
    )
    assert output.read_bytes() == b"previous"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not JSON"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"status": "completed"}),
        httpx.Response(200, json={"status": [], "job_id": DEFAULT_ID}),
    ],
)
def test_malformed_job_responses(cli, response):
    rc, _, _ = cli(["jobs", "status", DEFAULT_ID], lambda request: response)
    assert rc == 8


def test_cancel_requires_explicit_server_cancel_only_capability(cli):
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=schema(modern=False))
        raise AssertionError("Legacy DELETE must never be called")

    assert cli(["jobs", "cancel", DEFAULT_ID], handle)[0] == 8
    assert paths == ["/openapi.json"]


@pytest.mark.parametrize("completed", [False, True])
def test_cancel_only_cannot_delete_a_completed_job(cli, completed):
    def handle(request):
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=schema())
        assert request.url.path == f"/tts/{DEFAULT_ID}"
        assert (
            request.method == "DELETE" and request.url.params["cancel_only"] == "true"
        )
        if completed:
            return httpx.Response(
                409,
                json={
                    "detail": {
                        "code": "JOB_STATE_CONFLICT",
                        "message": "Private diagnostics",
                    }
                },
            )
        return httpx.Response(200, json={"job_id": DEFAULT_ID, "status": "cancelled"})

    rc, result, err = cli(["jobs", "cancel", DEFAULT_ID], handle)
    if completed:
        assert rc == 4 and result["error_code"] == "JOB_STATE_CONFLICT"
        assert "Private diagnostics" not in err
    else:
        assert rc == 0 and result["status"] == "cancelled"


def test_status_retries_are_bounded_and_returns_progress(cli):
    calls = 0

    def handle(request):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "job_id": DEFAULT_ID,
                "status": "processing",
                "progress": {
                    "phase": "synthesis",
                    "segments_completed": 1,
                    "segments_total": 3,
                    "notes": TEXT,
                },
            },
        )

    rc, result, _ = cli(["jobs", "status", DEFAULT_ID], handle)
    assert calls == 3 and rc == 0
    assert result["progress"] == {
        "phase": "synthesis",
        "segments_completed": 1,
        "segments_total": 3,
    }


class DripStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body
        self.emitted = 0
        self.closed = False

    async def __aiter__(self):
        for value in self.body:
            await asyncio.sleep(0.01)
            self.emitted += 1
            yield bytes([value])

    async def aclose(self):
        self.closed = True


def test_wait_deadline_cancels_a_progressing_status_response(cli):
    body = json.dumps({"job_id": DEFAULT_ID, "status": "completed"}).encode()
    stream = DripStream(body)

    def handle(request):
        return httpx.Response(200, stream=stream)

    rc, result, _ = cli(["jobs", "wait", DEFAULT_ID, "--timeout", "0.08"], handle)

    assert rc == 5 and result["job_id"] == DEFAULT_ID
    assert 0 < stream.emitted < len(body)
    assert stream.closed


def test_download_deadline_removes_a_partial_output(cli, tmp_path):
    body = b"x" * 100
    stream = DripStream(body)
    output = tmp_path / "voice.mp3"

    def handle(request):
        if request.url.path.startswith("/tts/status/"):
            status = evidence()
            status["artifact"]["size_bytes"] = len(body)
            status["artifact"]["sha256"] = hashlib.sha256(body).hexdigest()
            return httpx.Response(200, json=status)
        return httpx.Response(
            200, headers={"Content-Type": "audio/mpeg"}, stream=stream
        )

    rc, result, _ = cli(
        [
            "jobs",
            "download",
            DEFAULT_ID,
            "--output",
            str(output),
            "--request-timeout",
            "0.08",
        ],
        handle,
    )

    assert rc == 5 and result["job_id"] == DEFAULT_ID
    assert 0 < stream.emitted < len(body)
    assert stream.closed and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("runner_handles_sigint", [True, False])
def test_interrupted_submission_keeps_job_and_voice_identity(
    cli, caplog, runner_handles_sigint
):
    def delegate_sigint(signum, frame):
        signal.default_int_handler(signum, frame)

    async def handle(request):
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=schema())
        assert request.method == "POST" and request.url.path == "/tts/generate"
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(0)
        return httpx.Response(202, json={"job_id": DEFAULT_ID, "status": "queued"})

    # Asyncio in Python 3.10 leaves the handler in place. Exercise that signal
    # path alongside the newer runner's automatic main-task cancellation.
    old_handler = signal.signal(
        signal.SIGINT,
        signal.default_int_handler if runner_handles_sigint else delegate_sigint,
    )
    try:
        rc, result, stderr = cli(
            [
                "generate",
                "--voice",
                "george",
                "--text",
                TEXT,
                "--async",
                "--job-id",
                DEFAULT_ID,
            ],
            handle,
        )
    finally:
        signal.signal(signal.SIGINT, old_handler)

    assert rc == result["error"]["code"] == 130
    assert result["job_id"] == DEFAULT_ID and result["voice_profile"] == "george"
    assert "Traceback" not in stderr
    assert "unhandled exception during asyncio.run() shutdown" not in caplog.text
