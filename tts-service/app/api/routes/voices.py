# MIT License
#
# Copyright (c) 2026 Ayush Naik
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Voice profile management endpoints."""

from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from app.api.dependencies import AUTH_ERROR_RESPONSES, api_error, require_api_key
from app.core.exceptions import TTSEngineError
from app.domains.voices.registry import get_voice_registry
from app.domains.voices.upload import (
    MAX_TRANSCRIPT_BYTES,
    MAX_UPLOAD_BYTES,
    VOICE_FORMATS,
    validate_and_save,
)
from app.models.schemas import (
    APIErrorResponse,
    VoiceDeleteResponse,
    VoiceListResponse,
    VoiceUploadResponse,
)

logger = logging.getLogger(__name__)
_MAX_MULTIPART_BYTES = MAX_UPLOAD_BYTES + 16 * 1024

router = APIRouter(
    prefix='/voices',
    tags=['Voices'],
    dependencies=[Depends(require_api_key)],
    responses=AUTH_ERROR_RESPONSES,
)


class _UploadTooLarge(MultiPartException):
    pass


async def _bounded_upload_body(request: Request):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_MULTIPART_BYTES:
            raise _UploadTooLarge('Voice upload exceeds the request limit.')
        yield chunk


def _upload_error(status: int, code: str, message: str):
    logger.info('Voice profile upload declined with code "%s".', code)
    return api_error(status, code, message)


def _save_upload(
    file: UploadFile,
    dest: Path,
    *,
    source_format: str,
    overwrite: bool,
    consent_attested: bool,
    transcript: str,
) -> str:
    with tempfile.NamedTemporaryFile(suffix=f'.{source_format}') as incoming:
        shutil.copyfileobj(file.file, incoming)
        incoming.flush()
        return validate_and_save(
            Path(incoming.name),
            dest,
            source_format=source_format,
            overwrite=overwrite,
            consent_attested=consent_attested,
            transcript=transcript,
        )


@router.get(
    '',
    summary='List voice profiles',
    response_model=VoiceListResponse,
    description='Returns all registered voice profiles. The `default` profile is always present.',
    responses={
        200: {'description': 'Available voice profiles'},
        401: {'description': 'Missing Authorization header'},
        403: {'description': 'Invalid API key'},
    },
)
def list_voices():
    """List all available voice profiles."""
    registry = get_voice_registry()
    profiles = registry.list_profiles()
    return {'profiles': profiles, 'count': len(profiles)}


@router.post(
    '/upload',
    summary='Upload an authorized voice reference',
    response_model=VoiceUploadResponse,
    description=(
        'Upload or atomically replace a private voice profile. '
        'Accepts WAV, MP3, and M4A recordings up to 64 MiB and 5–120 seconds. '
        'WAV input requires at least 16 kHz. '
        'Use only voices you are authorized to use. MP3, M4A, and uploads with a '
        'transcript require consent=true. The original upload is discarded after '
        'normalization. Use overwrite=false for a temporary profile and DELETE '
        'the profile when any dependent jobs have finished.'
    ),
    status_code=201,
    openapi_extra={
        'requestBody': {
            'required': True,
            'content': {
                'multipart/form-data': {
                    'schema': {
                        'type': 'object',
                        'required': ['file'],
                        'properties': {
                            'file': {'type': 'string', 'format': 'binary'},
                            'consent': {
                                'type': 'boolean',
                                'description': 'Attest authorization to use the reference voice.',
                            },
                            'transcript': {
                                'type': 'string',
                                'maxLength': MAX_TRANSCRIPT_BYTES,
                                'description': 'Optional spoken transcript, at most 4096 UTF-8 bytes.',
                            },
                        },
                    },
                },
            },
        },
    },
    responses={
        201: {'description': 'Voice profile created'},
        400: {'model': APIErrorResponse, 'description': 'Invalid upload, format, or profile name'},
        409: {'model': APIErrorResponse, 'description': 'Profile already exists'},
        413: {'model': APIErrorResponse, 'description': 'Voice upload exceeds the size limit'},
        422: {'model': APIErrorResponse, 'description': 'Consent or audio validation failed'},
        503: {'model': APIErrorResponse, 'description': 'Voice storage or decoder unavailable'},
    },
)
async def upload_voice(
    name: str,
    request: Request,
    overwrite: bool = Query(True, description='Set false to require an unused profile name.'),
):
    if name == 'default':
        raise _upload_error(
            400, 'VOICE_PROFILE_RESERVED', 'Configure the default voice on the server'
        )
    media_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
    if media_type != 'multipart/form-data':
        raise _upload_error(400, 'VOICE_UPLOAD_INVALID', 'Send a multipart voice upload')
    declared_size = request.headers.get('content-length', '')
    try:
        if declared_size and int(declared_size) > _MAX_MULTIPART_BYTES:
            raise _upload_error(413, 'VOICE_UPLOAD_TOO_LARGE', 'Voice upload exceeds 64 MiB')
        form = await MultiPartParser(
            request.headers,
            _bounded_upload_body(request),
            max_files=1,
            max_fields=2,
            max_part_size=MAX_TRANSCRIPT_BYTES,
        ).parse()
    except _UploadTooLarge as exc:
        raise _upload_error(413, 'VOICE_UPLOAD_TOO_LARGE', 'Voice upload exceeds 64 MiB') from exc
    except (MultiPartException, ClientDisconnect, ValueError) as exc:
        raise _upload_error(
            400, 'VOICE_UPLOAD_INVALID', 'Malformed multipart voice upload'
        ) from exc

    try:
        file = form.get('file')
        if not isinstance(file, UploadFile) or not file.filename or len(form.getlist('file')) != 1:
            raise _upload_error(400, 'VOICE_UPLOAD_INVALID', 'Include a voice file')
        if file.size is not None and file.size > MAX_UPLOAD_BYTES:
            raise _upload_error(413, 'VOICE_UPLOAD_TOO_LARGE', 'Voice upload exceeds 64 MiB')
        source_format = Path(file.filename).suffix.lower().removeprefix('.')
        if source_format not in VOICE_FORMATS:
            raise _upload_error(400, 'VOICE_FORMAT_INVALID', 'Use a WAV, MP3, or M4A file')
        transcript = form.get('transcript', '')
        consent = form.get('consent')
        if (
            not isinstance(transcript, str)
            or len(transcript.encode()) > MAX_TRANSCRIPT_BYTES
            or consent not in (None, 'true', 'false')
            or len(form.getlist('transcript')) > 1
            or len(form.getlist('consent')) > 1
        ):
            raise _upload_error(
                400, 'VOICE_UPLOAD_INVALID', 'Send one valid consent and transcript value'
            )
        transcript = transcript.strip()
        if consent != 'true' and (consent == 'false' or source_format != 'wav' or transcript):
            raise _upload_error(
                422, 'VOICE_CONSENT_REQUIRED', 'Attest authorization with consent=true'
            )

        registry = get_voice_registry()
        try:
            dest = registry.profile_path(name)
        except ValueError as exc:
            raise _upload_error(400, 'VOICE_PROFILE_INVALID', str(exc)) from exc
        except OSError as exc:
            raise _upload_error(
                503, 'VOICE_UPLOAD_UNAVAILABLE', 'Voice storage is temporarily unavailable'
            ) from exc
        try:
            reference_id = await run_in_threadpool(
                _save_upload,
                file,
                dest,
                source_format=source_format,
                overwrite=overwrite,
                consent_attested=consent == 'true',
                transcript=transcript,
            )
        except FileExistsError as exc:
            raise _upload_error(
                409, 'VOICE_PROFILE_EXISTS', 'Voice profile already exists'
            ) from exc
        except TTSEngineError as exc:
            raise _upload_error(
                422, 'VOICE_REFERENCE_INVALID', 'Reference failed audio validation'
            ) from exc
        except (OSError, ValueError) as exc:
            raise _upload_error(
                503, 'VOICE_UPLOAD_UNAVAILABLE', 'Voice upload is temporarily unavailable'
            ) from exc
    finally:
        await form.close()

    from app.core.tts_engine import get_tts_engine

    get_tts_engine().invalidate_voice(name)
    return VoiceUploadResponse(profile=name, status='created', voice_reference_id=reference_id)


@router.delete(
    '/{name}',
    summary='Delete a voice profile',
    response_model=VoiceDeleteResponse,
    description=(
        'Permanently delete a named voice profile and its reference WAV. '
        'The `default` profile cannot be deleted.'
    ),
    responses={
        200: {'description': 'Voice profile deleted'},
        400: {'model': APIErrorResponse, 'description': 'Cannot delete the default profile'},
        404: {
            'model': APIErrorResponse,
            'description': 'No voice profile found with the given name',
        },
    },
)
def delete_voice(name: str):
    """Delete a named voice profile."""
    registry = get_voice_registry()
    try:
        registry.delete_profile(name)
    except ValueError as e:
        raise api_error(400, 'VOICE_PROFILE_INVALID', str(e)) from e
    except FileNotFoundError as e:
        raise api_error(404, 'VOICE_PROFILE_NOT_FOUND', str(e)) from e

    from app.core.tts_engine import get_tts_engine

    get_tts_engine().invalidate_voice(name)
    return {'profile': name, 'status': 'deleted'}
