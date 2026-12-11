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

import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi import Path as FastApiPath
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import AUTH_ERROR_RESPONSES, api_error, require_api_key
from app.core.exceptions import JobStoreError
from app.domains.job.store import get_job_store
from app.domains.voices.registry import (
    TEMPORARY_JOB_ID_PATTERN,
    get_voice_registry,
    new_temporary_profile,
)
from app.models.schemas import (
    APIErrorResponse,
    VoiceDeleteResponse,
    VoiceListResponse,
    VoiceUploadResponse,
)

router = APIRouter(
    prefix='/voices',
    tags=['Voices'],
    dependencies=[Depends(require_api_key)],
    responses=AUTH_ERROR_RESPONSES,
)


def _validate_and_save(source_path: Path, dest_path: Path, *, overwrite: bool) -> str:
    """Lazy import wrapper for validate_and_save."""
    from app.domains.voices.upload import validate_and_save

    return validate_and_save(source_path, dest_path, overwrite=overwrite)


def _save_upload(file: UploadFile, dest: Path, *, overwrite: bool) -> str:
    if not file.filename or not file.filename.lower().endswith('.wav'):
        raise api_error(400, 'VOICE_FORMAT_INVALID', 'Only WAV files are accepted')
    with tempfile.NamedTemporaryFile(suffix='.wav') as tmp:
        shutil.copyfileobj(file.file, tmp)
        tmp.flush()
        try:
            return _validate_and_save(Path(tmp.name), dest, overwrite=overwrite)
        except FileExistsError as exc:
            raise api_error(409, 'VOICE_PROFILE_EXISTS', 'Voice profile already exists') from exc
        except Exception as exc:
            raise api_error(
                422, 'VOICE_REFERENCE_INVALID', 'Reference WAV failed audio validation'
            ) from exc


def _save_temporary_upload(file: UploadFile, job_id: str) -> VoiceUploadResponse:
    name = new_temporary_profile(job_id)
    dest = get_voice_registry().temporary_path(job_id, name)
    dest.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        dest.parent.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise api_error(409, 'VOICE_PROFILE_EXISTS', 'This job already has an upload') from exc
    try:
        reference_id = _save_upload(file, dest, overwrite=False)
    except Exception:
        dest.parent.rmdir()
        raise
    return VoiceUploadResponse(profile=name, status='created', voice_reference_id=reference_id)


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
    summary='Upload a voice profile',
    response_model=VoiceUploadResponse,
    description=(
        'Upload or atomically replace a named voice profile. '
        'Use an authorized WAV (5–120 seconds, at least 16 kHz). '
        'Once uploaded, reference it in synthesis requests via `voice_profile`. '
        'The `default` profile name is reserved.'
    ),
    status_code=201,
    responses={
        201: {'description': 'Voice profile created'},
        400: {
            'model': APIErrorResponse,
            'description': 'Invalid profile name, reserved name, or non-WAV file',
        },
        409: {
            'model': APIErrorResponse,
            'description': 'Profile already exists and overwrite is false',
        },
        422: {'model': APIErrorResponse, 'description': 'Audio file failed validation'},
    },
)
def upload_voice(
    name: str,
    file: UploadFile = File(...),
    overwrite: bool = Query(True, description='Set false to require an unused profile name.'),
):
    """Upload a WAV reference for a named profile."""
    if name == 'default':
        raise api_error(400, 'VOICE_PROFILE_RESERVED', 'Configure the default voice on the server')

    registry = get_voice_registry()
    try:
        dest = registry.profile_path(name)
    except ValueError as exc:
        raise api_error(400, 'VOICE_PROFILE_INVALID', str(exc)) from exc

    reference_id = _save_upload(file, dest, overwrite=overwrite)

    from app.core.tts_engine import get_tts_engine

    get_tts_engine().invalidate_voice(name)
    return VoiceUploadResponse(profile=name, status='created', voice_reference_id=reference_id)


@router.post(
    '/temporary/{job_id}',
    summary='Upload a private reference for one job',
    response_model=VoiceUploadResponse,
    status_code=201,
    description=(
        'Upload a create-only WAV for this job ID. Submit it with temporary_voice=true '
        'and the returned profile name. The service removes the WAV when the job is terminal.'
    ),
)
async def upload_temporary_voice(
    job_id: str = FastApiPath(..., pattern=f'^{TEMPORARY_JOB_ID_PATTERN}$'),
    file: UploadFile = File(...),
):
    try:
        if await get_job_store().get(job_id, strict=True):
            raise api_error(409, 'JOB_ID_CONFLICT', 'A job already uses this identifier')
    except JobStoreError as exc:
        raise api_error(503, 'JOB_STORE_UNAVAILABLE', 'Unable to check the job identifier') from exc
    return await run_in_threadpool(_save_temporary_upload, file, job_id)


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
