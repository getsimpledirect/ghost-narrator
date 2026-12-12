"""HTTP requests and response validation for the Narrator API."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

ACTIVE = {"queued", "processing", "paused"}
FAILED = {"failed", "cancelled", "deleted"}
VALID_JOB = re.compile(r"[a-z0-9_-]{1,200}")
VALID_PROFILE = re.compile(r"[a-zA-Z0-9_-]{1,100}")
SHA256 = re.compile(r"[0-9a-fA-F]{64}")
ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}")


class NarratorError(Exception):
    def __init__(self, code: int, message: str, **context: Any) -> None:
        super().__init__(message)
        self.code = code
        self.context = context


def url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        valid_port = parsed.port is None or parsed.port > 0
    except (ValueError, UnicodeError):
        raise NarratorError(2, "Use a valid service endpoint.") from None
    if (
        not hostname
        or not valid_port
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.scheme not in {"http", "https"}
        or any(char.isspace() or char == "\\" for char in value)
    ):
        raise NarratorError(
            2, "Use a service URL without credentials, query or fragment."
        )
    if parsed.scheme == "http" and hostname != "localhost":
        try:
            is_loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            is_loopback = False
        if not is_loopback:
            raise NarratorError(2, "Use HTTPS or an authorized loopback tunnel.")
    return value.rstrip("/") + "/"


def budget(deadline: float | None, default: float) -> float:
    if deadline is None:
        return default
    left = deadline - time.monotonic()
    if left <= 0:
        raise NarratorError(5, "Timed out. Check the job before trying again.")
    return min(left, default)


def json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except (ValueError, UnicodeError):
        raise NarratorError(8, "The service did not return valid JSON.") from None
    if not isinstance(body, dict):
        raise NarratorError(8, "The service returned an unexpected JSON response.")
    return body


def check_http(response: httpx.Response) -> None:
    status = response.status_code
    if response.is_success:
        return
    context: dict[str, Any] = {"http_status": status}
    if response.is_stream_consumed and response.headers.get(
        "content-type", ""
    ).startswith("application/json"):
        try:
            detail = json_object(response).get("detail")
        except NarratorError:
            detail = None
        code = detail.get("code") if isinstance(detail, dict) else None
        if isinstance(code, str) and ERROR_CODE.fullmatch(code):
            context["error_code"] = code
    if status in {401, 403}:
        raise NarratorError(3, "The service rejected the API credential.", **context)
    # Error details can echo request text or filesystem paths on current servers.
    raise NarratorError(4, "The service rejected the request.", **context)


def job_status(body: dict[str, Any], job_id: str) -> str:
    status = body.get("status")
    if (
        body.get("job_id") != job_id
        or not isinstance(status, str)
        or status not in ACTIVE | FAILED | {"completed"}
    ):
        raise NarratorError(8, "The service did not return a recognized job status.")
    return status


class API:
    def __init__(
        self, client: httpx.AsyncClient, token: str, request_timeout: float
    ) -> None:
        self.client = client
        self.token = token
        self.request_timeout = request_timeout

    def headers(self) -> dict[str, str]:
        if not self.token:
            raise NarratorError(3, "Set VINCI_NARRATOR_API_KEY or --api-key-file.")
        return {"Authorization": f"Bearer {self.token}"}

    async def request(
        self,
        method: str,
        path: str,
        *,
        private: bool = True,
        deadline: float | None = None,
        accepted: tuple[int, ...] = (),
        **kwargs: Any,
    ) -> httpx.Response:
        headers = self.headers() if private else {}
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                timeout = budget(deadline, self.request_timeout)
                response = await asyncio.wait_for(
                    self.client.request(
                        method, path, headers=headers, timeout=timeout, **kwargs
                    ),
                    timeout=timeout,
                )
            except (asyncio.TimeoutError, httpx.TimeoutException):
                if attempt == attempts - 1:
                    raise NarratorError(
                        5, "The service request timed out. Check before retrying."
                    ) from None
            except httpx.HTTPError:
                if attempt == attempts - 1:
                    raise NarratorError(
                        4, "Could not reach the service. Check before retrying."
                    ) from None
            else:
                if response.status_code in accepted:
                    return response
                if attempt == attempts - 1 or response.status_code not in {
                    429,
                    502,
                    503,
                    504,
                }:
                    check_http(response)
                    return response
            await asyncio.sleep(budget(deadline, 0.25 * (2**attempt)))
        raise AssertionError("request did not finish")

    async def object(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        return json_object(await self.request(method, path, **kwargs))

    async def openapi(self) -> dict[str, Any]:
        schema = await self.object("GET", "openapi.json", private=False)
        if not isinstance(schema.get("paths"), dict):
            raise NarratorError(8, "The service did not publish its OpenAPI paths.")
        return schema

    async def status(
        self, job_id: str, deadline: float | None = None
    ) -> dict[str, Any]:
        body = await self.object("GET", f"tts/status/{job_id}", deadline=deadline)
        job_status(body, job_id)
        return body


def has_verified_api(schema: dict[str, Any]) -> bool:
    try:
        request = schema["paths"]["/tts/generate"]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]
        if "$ref" in request:
            request = schema["components"]["schemas"][request["$ref"].rsplit("/", 1)[1]]
        properties = request["properties"]
    except (KeyError, TypeError, AttributeError):
        raise NarratorError(
            8, "The service did not publish a generation request schema."
        ) from None
    if not isinstance(properties, dict) or "preserve_source_wording" not in properties:
        raise NarratorError(8, "This service does not advertise exact-text generation.")
    return "verification_mode" in properties


def advertised_parameter(
    schema: dict[str, Any], path: str, method: str, name: str
) -> bool:
    paths = schema["paths"]
    operation = paths.get(path)
    if not isinstance(operation, dict) or not isinstance(operation.get(method), dict):
        return False
    parameters = operation[method].get("parameters", [])
    return isinstance(parameters, list) and any(
        isinstance(parameter, dict)
        and parameter.get("name") == name
        and parameter.get("in") == "query"
        for parameter in parameters
    )
