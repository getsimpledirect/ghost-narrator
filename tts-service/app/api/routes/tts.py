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

"""
TTS API routes.

Endpoints for text-to-speech generation, job status, and audio download.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, BinaryIO, Optional

import anyio
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    HTTPException,
    Query,
)
from fastapi import Path as FastApiPath
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from app.api.dependencies import AUTH_ERROR_RESPONSES, api_error, require_api_key
from app.config import (
    GCS_AUDIO_PREFIX,
    MAX_JOB_ID_LENGTH,
    MAX_TEXT_LENGTH,
    N8N_CALLBACK_URL,
    OUTPUT_DIR,
    PRIVATE_NARRATION_DIR,
    PRIVATE_NARRATION_RESUME_ENABLED,
    RESERVED_OUTPUT_DIRS,
    STORAGE_BACKEND,
    VALID_JOB_ID_PATTERN,
)
from app.core.exceptions import InvalidArtifactError, JobStoreError
from app.domains.job.checkpoints import (
    CheckpointConflict,
    CheckpointRun,
    admission_matches,
    NarrationStopped,
    sha256_file,
)
from app.domains.job.runner import run_tts_job
from app.domains.job.state import TERMINAL_STATES
from app.domains.job.store import get_job_store, remove_local_download
from app.domains.voices.registry import (
    InvalidReferenceError,
    get_voice_registry,
)
from app.models.schemas import (
    APIErrorResponse,
    GenerateRequest,
    GenerateResponse,
    JobDeleteResponse,
    JobListResponse,
    StatusResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix='/tts',
    tags=['TTS'],
    dependencies=[Depends(require_api_key)],
    responses=AUTH_ERROR_RESPONSES,
)


def _sanitize_job_id(job_id: str | None) -> str:
    """
    Sanitize and validate a job ID.

    Args:
        job_id: Optional custom job ID.

    Returns:
        A sanitized job ID or a new UUID if none provided.

    Raises:
        HTTPException: If job ID is invalid.
    """
    if not job_id:
        return str(uuid.uuid4())

    # Sanitize: strip, replace spaces, lowercase
    sanitized = job_id.strip().replace(' ', '-').lower()

    if len(sanitized) > MAX_JOB_ID_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f'job_id exceeds maximum length of {MAX_JOB_ID_LENGTH} characters',
        )

    if not VALID_JOB_ID_PATTERN.match(sanitized):
        raise HTTPException(
            status_code=422,
            detail='job_id must contain only alphanumeric characters, hyphens, and underscores',
        )

    return sanitized


async def _read_job(job_store, job_id: str) -> dict[str, Any] | None:
    try:
        return await job_store.get(job_id, strict=True)
    except JobStoreError as exc:
        raise api_error(
            503, 'JOB_STORE_UNAVAILABLE', 'Unable to read job state. Retry with the same job ID.'
        ) from exc


_running_submissions: set[tuple[str, float]] = set()


async def _run_submission(job_id: str, submission: dict[str, Any]) -> None:
    key = (job_id, submission['created_at'])
    if key in _running_submissions:
        return
    _running_submissions.add(key)
    try:
        await run_tts_job(
            job_id,
            submission['text'],
            submission['gcs_object_path'],
            submission['site_slug'],
            submission['preserve_source_wording'],
            **(
                {'article_sha256': submission['article_sha256']}
                if submission.get('article_sha256')
                else {}
            ),
        )
    finally:
        _running_submissions.discard(key)


async def _existing_submission(
    tasks: BackgroundTasks, job_id: str, existing: dict[str, Any], initial: dict[str, Any]
) -> GenerateResponse:
    fingerprint = existing.get('request_sha256')
    article_digest = initial.get('article_sha256')
    if existing.get('article_sha256') != article_digest:
        matches = False
    elif fingerprint is None and article_digest:
        matches = (
            existing.get('text') == initial['text']
            and existing.get('site_slug', 'site') == initial['site_slug']
            and existing.get('preserve_source_wording') is True
        )
    elif fingerprint is None:
        # Older records may still hold their original durable request.
        matches = (
            existing.get('text') == initial['text']
            and existing.get('gcs_object_path') == initial['gcs_object_path']
            and existing.get('site_slug', 'site') == initial['site_slug']
            and initial['voice_profile'] == 'default'
            and initial['preserve_source_wording'] == bool(existing.get('preserve_source_wording'))
            and initial['verification']['mode']
            == ('verified' if existing.get('preserve_source_wording') else 'unverified')
        )
    else:
        matches = fingerprint == initial['request_sha256']
    if not matches:
        logger.warning('Job ID "%s" conflicts with an existing request; use another job ID', job_id)
        raise api_error(
            409, 'JOB_ID_CONFLICT', 'Job ID already belongs to a different or unknown request'
        )
    if article_digest:
        existing = await _project_private_job(job_id, existing)
        existing = await _verify_private_completion(job_id, existing)
    elif existing['status'] == 'queued' and existing.get('voice_reference_id'):
        # A prior Redis SET may have succeeded while its reply or the HTTP
        # response was lost. A queued replay can start the durable work.
        tasks.add_task(_run_submission, job_id, existing)
    return GenerateResponse(job_id=job_id, status=existing['status'])


@router.post(
    '/generate',
    response_model=GenerateResponse,
    status_code=202,
    summary='Submit a TTS job',
    description=(
        'Submit narration-ready text (up to 100,000 characters). Standalone defaults to '
        'exact text and verified audio. Deployments with an n8n callback and existing '
        'Ghost publish/backfill IDs keep the legacy rewrite default. Explicit request '
        'values override these defaults. '
        'Send the same job ID and request to replay a submission within the job store retention '
        'window. A replay keeps the originally selected reference. A different request returns 409. '
        'Poll status for verification and use its artifact download URL.'
    ),
    responses={
        400: {'model': APIErrorResponse, 'description': 'Invalid voice profile name or reference'},
        404: {'model': APIErrorResponse, 'description': 'Voice profile does not exist'},
        409: {'model': APIErrorResponse, 'description': 'Job ID is bound to a different request'},
        503: {'model': APIErrorResponse, 'description': 'Job store or default voice unavailable'},
    },
)
async def generate(
    background_tasks: BackgroundTasks,
    request: GenerateRequest = Body(
        ...,
        openapi_examples={
            'basic': {
                'summary': 'Basic text synthesis',
                'description': 'Simple text with custom job ID and site slug.',
                'value': {
                    'text': 'Hello, this is a test of the text-to-speech system.',
                    'job_id': 'article-12345',
                    'site_slug': 'my-blog',
                },
            },
            'minimal': {
                'summary': 'Minimal request',
                'description': 'Only the required text field, all others use defaults.',
                'value': {
                    'text': 'Welcome to our podcast. Today we discuss the latest trends in artificial intelligence and machine learning.',
                },
            },
            'full': {
                'summary': 'Full request with custom GCS path',
                'description': 'All fields populated including a custom GCS output path.',
                'value': {
                    'text': 'Breaking news: Scientists have discovered a new species of deep-sea fish in the Pacific Ocean.',
                    'job_id': 'news-2024-06-15-pacific-discovery',
                    'storage_path': 'audio/news/2024/06/pacific-discovery.mp3',
                    'site_slug': 'news-daily',
                },
            },
        },
    ),
) -> GenerateResponse:
    """Submit a TTS job for background processing."""
    if len(request.text) > MAX_TEXT_LENGTH:
        raise api_error(400, 'TEXT_TOO_LONG', f'Text exceeds {MAX_TEXT_LENGTH} characters')

    job_id = _sanitize_job_id(request.job_id)
    voice_options = {}
    if request.temporary_voice:
        if request.job_id != job_id:
            raise api_error(400, 'VOICE_PROFILE_INVALID', 'Use the original temporary voice job ID')
        voice_options['temporary_job_id'] = job_id
    site_slug = request.site_slug or 'site'
    private = request.article_sha256 is not None
    if private:
        if not PRIVATE_NARRATION_RESUME_ENABLED or STORAGE_BACKEND != 'local':
            raise api_error(
                409,
                'PRIVATE_NARRATION_DISABLED',
                'Resumable narration requires a private local worker',
            )
        if (
            not request.job_id
            or request.preserve_source_wording is not True
            or request.storage_path
            or request.voice_profile != 'default'
            or request.temporary_voice
            or request.verification_mode == 'unverified'
        ):
            raise api_error(
                422,
                'PRIVATE_NARRATION_REQUEST_INVALID',
                'Provide a job ID and verified exact text with the installed default voice and no storage path',
            )
    legacy_narration = bool(N8N_CALLBACK_URL) or job_id.startswith(
        (f'{site_slug.lower()}-pid-', f'backfill-{site_slug.lower()}-pid-')
    )
    preserve_source_wording = request.preserve_source_wording
    if preserve_source_wording is None:
        preserve_source_wording = not legacy_narration
    mode = request.verification_mode or (
        'unverified' if legacy_narration and not preserve_source_wording else 'verified'
    )
    gcs_object_path = request.storage_path or f'{GCS_AUDIO_PREFIX}/{site_slug}/{job_id}.mp3'
    path_parts = Path(gcs_object_path).parts
    if path_parts and path_parts[0].casefold() in RESERVED_OUTPUT_DIRS:
        raise api_error(400, 'STORAGE_PATH_INVALID', 'Storage path is reserved')
    input_sha256 = hashlib.sha256(request.text.encode('utf-8')).hexdigest()
    fingerprint_payload = [
        input_sha256,
        gcs_object_path,
        site_slug,
        request.voice_profile,
        preserve_source_wording,
        mode,
    ]
    if request.temporary_voice:
        fingerprint_payload.append('temporary_voice')
    elif private:
        fingerprint_payload.append(request.article_sha256)
    initial_data = {
        'status': 'queued',
        'created_at': time.time(),
        'text': request.text,
        'gcs_object_path': gcs_object_path,
        'site_slug': site_slug,
        'preserve_source_wording': preserve_source_wording,
        'resume_count': 0,
        'voice_profile': request.voice_profile,
        'input_sha256': input_sha256,
        'request_sha256': hashlib.sha256(json.dumps(fingerprint_payload).encode()).hexdigest(),
        'narration_mode': 'source_preserved' if preserve_source_wording else 'rewrite',
        'verification': {'mode': mode, 'status': 'pending'},
        'progress': {'phase': 'queued'},
    }
    if request.temporary_voice:
        initial_data['temporary_voice'] = True
    elif private:
        initial_data.update(
            status='admitting',
            article_sha256=request.article_sha256,
            script_sha256=input_sha256,
            verified_clips=0,
            safe_to_resume=False,
        )
    job_store = get_job_store()
    if existing := await _read_job(job_store, job_id):
        return await _existing_submission(background_tasks, job_id, existing, initial_data)
    if _has_private_receipt(job_id):
        raise api_error(
            409,
            'JOB_ID_CONFLICT',
            'Worker checkpoints exist without the job record; reconcile locally',
        )

    registry = get_voice_registry()
    try:
        voice = await run_in_threadpool(
            registry.identify, request.voice_profile, validate=True, **voice_options
        )
    except FileNotFoundError as exc:
        status = 503 if request.voice_profile == 'default' else 404
        raise api_error(
            status, 'VOICE_PROFILE_NOT_FOUND', 'Selected voice profile is unavailable'
        ) from exc
    except InvalidReferenceError as exc:
        raise api_error(400, 'VOICE_REFERENCE_INVALID', str(exc)) from exc
    except ValueError as exc:
        raise api_error(400, 'VOICE_PROFILE_INVALID', str(exc)) from exc
    except OSError as exc:
        raise api_error(
            503, 'VOICE_REFERENCE_UNAVAILABLE', 'Could not read the selected voice reference'
        ) from exc

    initial_data.update(
        voice_reference_id=voice.reference_id, reference_transcript=voice.transcript
    )
    try:
        if PRIVATE_NARRATION_RESUME_ENABLED:
            created = await job_store.create_if_not_exists(job_id, initial_data, durable=True)
        else:
            created = await job_store.create_if_not_exists(job_id, initial_data)
    except JobStoreError as exc:
        raise api_error(
            503,
            'JOB_STORE_UNAVAILABLE',
            'Unable to confirm submission. Retry with the same job ID.',
        ) from exc
    if not created:
        if existing := await _read_job(job_store, job_id):
            return await _existing_submission(background_tasks, job_id, existing, initial_data)
        raise api_error(
            503,
            'JOB_STORE_UNAVAILABLE',
            'Unable to confirm submission. Retry with the same job ID.',
        )

    # Record metrics for new job creation
    from app.api.routes.metrics import record_job_created

    record_job_created()

    # gcs_object_path was computed above and persisted into initial_data so the
    # orphan reaper can resume the job after a restart with the same path.

    # Add job to background tasks
    background_tasks.add_task(_run_submission, job_id, initial_data)

    logger.info(f'TTS job queued: {job_id}')

    return GenerateResponse(job_id=job_id, status='queued')


_WORKER_STATE_UNKNOWN = {
    'status': 'blocked',
    'error': 'Worker state is unknown. Reconcile the previous attempt before retrying.',
    'safe_to_resume': False,
    'artifact_sha256': None,
    'artifact': None,
    'verification': None,
    '_worker_state_unknown': True,
}


def _private_job_status(checkpoints: CheckpointRun, job: dict) -> dict:
    """Project the bound worker outcome over a possibly stale Redis record."""
    try:
        receipt = checkpoints.read_attempt()
        job = {**job, '_private_attempt': receipt['attempt'] if receipt else 0}
        if receipt is not None and 'outcome' in receipt:
            outcome = receipt['outcome']
            if (
                not isinstance(outcome, dict)
                or outcome.get('status') not in ('blocked', 'stopped', 'completed')
                or type(outcome.get('safe_to_resume')) is not bool
                or type(outcome.get('verified_clips')) is not int
            ):
                raise CheckpointConflict('Invalid private attempt outcome')
            if not admission_matches(receipt, job):
                return {**job, **_WORKER_STATE_UNKNOWN}
            status = {**job, 'artifact': None, 'verification': None, **outcome}
            if status['safe_to_resume'] and checkpoints.worker_is_active():
                status['safe_to_resume'] = False
            return status
        if receipt and receipt.get('reaped') is True:
            return {
                **job,
                **_WORKER_STATE_UNKNOWN,
                'error': 'Worker interrupted. Resume explicitly to retry the reconciled attempt.',
                '_worker_state_unknown': False,
            }
        if job['status'] in ('admitting', 'blocked', 'stopped', 'completed'):
            return {**job, **_WORKER_STATE_UNKNOWN}
        if job['status'] in ('queued', 'processing', 'paused'):
            deadline = receipt.get('deadline_at') if receipt else None
            deadline_unknown = deadline is None and job['status'] != 'queued'
            deadline_expired = deadline is not None and (
                not isinstance(deadline, (int, float)) or time.time() >= deadline
            )
            if (
                not receipt
                or job.get('private_attempt') != receipt['attempt']
                or deadline_unknown
                or deadline_expired
                or not checkpoints.worker_is_active()
            ):
                return {**job, **_WORKER_STATE_UNKNOWN}
        return job
    except (CheckpointConflict, OSError):
        return {**job, **_WORKER_STATE_UNKNOWN}


def _has_private_receipt(job_id: str) -> bool:
    return CheckpointRun(OUTPUT_DIR, job_id, '', '', '').attempt_file.exists()


async def _project_private_job(job_id: str, job: dict[str, Any]) -> dict[str, Any]:
    if not job.get('article_sha256'):
        return job
    if not job.get('text') or not job.get('site_slug'):
        return {**job, **_WORKER_STATE_UNKNOWN}
    checkpoints = CheckpointRun(
        OUTPUT_DIR, job_id, job['article_sha256'], job['text'], job['site_slug']
    )
    return await asyncio.to_thread(_private_job_status, checkpoints, job)


async def _read_current_job(job_id: str) -> dict[str, Any] | None:
    try:
        job = await _read_job(get_job_store(), job_id)
    except HTTPException as exc:
        if exc.status_code != 503 or not _has_private_receipt(job_id):
            raise
        return _WORKER_STATE_UNKNOWN.copy()
    if job:
        return await _project_private_job(job_id, job)
    if _has_private_receipt(job_id):
        return _WORKER_STATE_UNKNOWN.copy()
    return job


def _private_preview_file(job_id: str, job: dict) -> Path:
    checkpoints = CheckpointRun(
        OUTPUT_DIR, job_id, job['article_sha256'], job['text'], job['site_slug']
    )
    preview = checkpoints.directory / 'preview.mp3'
    if not job.get('local_path') or Path(job['local_path']) != preview or not preview.is_file():
        raise FileNotFoundError('Private preview is missing')
    if (
        preview.resolve()
        != OUTPUT_DIR.resolve() / PRIVATE_NARRATION_DIR / checkpoints.directory.name / 'preview.mp3'
    ):
        raise ValueError('Private preview path does not match its job')
    return preview


async def _verify_private_completion(job_id: str, job: dict) -> dict:
    if job.get('article_sha256') and job['status'] == 'completed':
        try:

            def verify() -> None:
                if sha256_file(_private_preview_file(job_id, job)) != job.get('artifact_sha256'):
                    raise ValueError('Private preview failed its checksum check')

            await asyncio.to_thread(verify)
        except (OSError, ValueError):
            return {
                **job,
                **_WORKER_STATE_UNKNOWN,
                'error': 'Private preview could not be verified.',
            }
    return job


@router.get(
    '/status/{job_id}',
    response_model=StatusResponse,
    summary='Get job status',
    description=(
        'Returns the current status and metadata for a job. '
        'Poll this endpoint after submitting a job. '
        'Typical lifecycle: `queued` → `processing` → `completed` (or `failed`).\n\n'
        'If the service restarts while the job is in `queued`, the orphan reaper '
        'resumes it transparently — clients may observe `queued` for slightly '
        'longer than usual, then `processing` once a worker picks it up. Jobs '
        'that were already `processing`/`paused` at restart are marked `failed` '
        'with `error` indicating the orphan recovery (mid-pipeline state cannot '
        'be reconstructed).'
    ),
    responses={
        200: {'description': 'Job status and metadata'},
        404: {'model': APIErrorResponse, 'description': 'No job found with the given ID'},
    },
)
async def get_status(
    job_id: str = FastApiPath(..., pattern=r'^[a-zA-Z0-9_-]{1,200}$'),
) -> StatusResponse:
    """Get the status of a TTS job."""
    job_data = await _read_current_job(job_id)

    if not job_data:
        raise api_error(404, 'JOB_NOT_FOUND', 'Job not found')

    job_data = await _verify_private_completion(job_id, job_data)
    return StatusResponse(job_id=job_id, **job_data)


@router.get(
    '/download/{job_id}',
    summary='Download generated audio',
    description=(
        'Download the synthesised MP3 directly from the server. '
        'Available for completed jobs with a retained local copy, including cloud-backed jobs. '
        'The response includes an ETag derived from the stored artifact SHA-256 when available.'
    ),
    responses={
        200: {'description': 'MP3 audio file', 'content': {'audio/mpeg': {}}},
        404: {'model': APIErrorResponse, 'description': 'No job found with the given ID'},
        409: {'model': APIErrorResponse, 'description': 'Job is not yet completed'},
        410: {
            'model': APIErrorResponse,
            'description': 'Audio file is unavailable or fails integrity checks',
        },
    },
)
async def download(
    job_id: str = FastApiPath(..., pattern=r'^[a-zA-Z0-9_-]+$', max_length=200),
) -> FileResponse:
    """Download the generated MP3 audio file."""
    job = await _read_current_job(job_id)
    if not job:
        raise api_error(404, 'JOB_NOT_FOUND', 'Job not found')
    if job['status'] != 'completed':
        raise api_error(
            409, 'JOB_NOT_COMPLETED', 'Only completed jobs have a downloadable artifact'
        )

    if job.get('article_sha256'):
        try:
            file_path = _private_preview_file(job_id, job)
            checksum = job.get('artifact_sha256')
            if not checksum:
                raise ValueError('Private preview checksum is missing')
            artifact = {**(job.get('artifact') or {}), 'sha256': checksum}
            return await run_in_threadpool(_verified_download, file_path, job_id, artifact)
        except OSError as exc:
            raise api_error(410, 'ARTIFACT_UNAVAILABLE', 'Private preview is unavailable') from exc
        except (ValueError, InvalidArtifactError) as exc:
            raise api_error(409, 'ARTIFACT_INTEGRITY_FAILED', str(exc)) from exc

    local_path = job.get('local_path')
    artifact = job.get('artifact')
    if not local_path:
        raise api_error(410, 'ARTIFACT_UNAVAILABLE', 'Audio file path was not recorded')
    file_path = Path(local_path).resolve()
    if not file_path.is_relative_to(OUTPUT_DIR.resolve()):
        raise api_error(410, 'ARTIFACT_UNAVAILABLE', 'Audio file is no longer available')

    try:
        return await run_in_threadpool(_verified_download, file_path, job_id, artifact)
    except OSError as exc:
        raise api_error(410, 'ARTIFACT_UNAVAILABLE', 'Audio file is no longer available') from exc
    except (ValueError, InvalidArtifactError) as exc:
        raise api_error(410, 'ARTIFACT_INTEGRITY_FAILED', str(exc)) from exc


class _ArtifactDownload(FileResponse):
    def __init__(self, audio: BinaryIO, **kwargs):
        self._audio = audio
        # Older Starlette versions open self.path directly. The descriptor
        # path still binds that open to the already verified inode.
        super().__init__(f'/dev/fd/{audio.fileno()}', **kwargs)

    @asynccontextmanager
    async def _open_file(self):
        yield anyio.wrap_file(self._audio)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The server must consume the file before this response closes it.
        extensions = dict(scope.get('extensions', {}))
        extensions.pop('http.response.pathsend', None)
        try:
            await super().__call__({**scope, 'extensions': extensions}, receive, send)
        finally:
            self._audio.close()


def _verified_download(
    file_path: Path, job_id: str, artifact: dict[str, Any] | None
) -> FileResponse:
    def open_regular(path: str, flags: int) -> int:
        return os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))

    audio = open(file_path, 'rb', opener=open_regular)
    try:
        info = os.fstat(audio.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            raise ValueError('Artifact integrity check failed')
        if artifact:
            checksum = hashlib.file_digest(audio, 'sha256').hexdigest()
            if (
                info.st_size != artifact.get('size_bytes', info.st_size)
                or checksum != artifact['sha256']
            ):
                raise ValueError('Artifact integrity check failed')
        else:
            from app.domains.synthesis.quality import inspect_mp3

            _, _, checksum = inspect_mp3(audio)
        audio.seek(0)
        return _ArtifactDownload(
            audio,
            stat_result=info,
            media_type='audio/mpeg',
            filename=f'{job_id}.mp3',
            headers={'ETag': '"' + checksum + '"'},
        )
    except BaseException:
        audio.close()
        raise


@router.post(
    '/pause/{job_id}',
    response_model=StatusResponse,
    summary='Pause a job',
    description=(
        'Pause an active TTS job. Synthesis stops after the current chunk finishes. '
        'Resume later with `POST /tts/resume/{job_id}`.'
    ),
    responses={
        200: {'description': 'Job paused successfully'},
        404: {'model': APIErrorResponse, 'description': 'No job found with the given ID'},
        409: {'description': 'Job is already completed or failed and cannot be paused'},
    },
)
async def pause_job(
    job_id: str = FastApiPath(..., pattern=r'^[a-zA-Z0-9_-]+$', max_length=200),
) -> StatusResponse:
    """Pause a TTS job."""
    job_store = get_job_store()
    job = await _read_current_job(job_id)
    if not job:
        raise api_error(404, 'JOB_NOT_FOUND', 'Job not found')
    status = job['status']
    if status == 'paused':
        return StatusResponse(job_id=job_id, **job)
    if status not in ('queued', 'processing'):
        raise api_error(409, 'JOB_STATE_CONFLICT', 'Only queued or processing jobs can be paused')

    await _transition_job(
        job_store,
        job_id,
        job,
        {'status': 'paused', 'paused_from': status},
        expected_fields={'private_attempt': job['private_attempt']}
        if job.get('article_sha256')
        else None,
    )
    return StatusResponse(job_id=job_id, **{**job, 'status': 'paused'})


@router.post(
    '/resume/{job_id}',
    response_model=StatusResponse,
    summary='Resume a TTS job',
    description=(
        'Resume a paused job or request admission of an eligible private checkpoint retry. '
        'Poll status to confirm whether the private attempt was admitted.'
    ),
    responses={
        200: {'description': 'Job resumed successfully'},
        404: {'model': APIErrorResponse, 'description': 'No job found with the given ID'},
        409: {'description': 'Job is not in paused state'},
    },
)
async def resume_job(
    background_tasks: BackgroundTasks,
    job_id: str = FastApiPath(..., pattern=r'^[a-zA-Z0-9_-]+$', max_length=200),
) -> StatusResponse:
    """Resume a TTS job."""
    job_store = get_job_store()
    job = await _read_current_job(job_id)
    if not job:
        raise api_error(404, 'JOB_NOT_FOUND', 'Job not found')
    if job.get('_worker_state_unknown'):
        raise HTTPException(409, job['error'])
    if job.get('article_sha256') and job['status'] in ('blocked', 'stopped'):
        if not PRIVATE_NARRATION_RESUME_ENABLED or STORAGE_BACKEND != 'local':
            raise api_error(
                409,
                'PRIVATE_NARRATION_DISABLED',
                'Resumable narration requires a private local worker',
            )
        checkpoints = CheckpointRun(
            OUTPUT_DIR, job_id, job['article_sha256'], job['text'], job['site_slug']
        )
        try:
            previous = await asyncio.to_thread(
                checkpoints.reconcile, job['_private_attempt'], require_authority=True
            )
        except OSError as exc:
            raise HTTPException(409, 'Private attempt could not be reconciled.') from exc
        except (CheckpointConflict, NarrationStopped) as exc:
            raise HTTPException(409, str(exc)) from exc
        background_tasks.add_task(
            run_tts_job,
            job_id,
            job['text'],
            job['gcs_object_path'],
            job['site_slug'],
            True,
            article_sha256=job['article_sha256'],
            retry_after=previous,
        )
        return StatusResponse(
            job_id=job_id, **{**job, 'status': 'admitting', 'error': None, 'safe_to_resume': False}
        )
    if job['status'] != 'paused':
        raise api_error(409, 'JOB_STATE_CONFLICT', 'Job must be paused to resume')
    resumed_status = job.get('paused_from', 'processing')
    await _transition_job(
        job_store,
        job_id,
        job,
        {'status': resumed_status},
        expected_fields={'private_attempt': job['private_attempt']}
        if job.get('article_sha256')
        else None,
    )
    return StatusResponse(job_id=job_id, **{**job, 'status': resumed_status})


async def _transition_job(
    job_store,
    job_id: str,
    job: dict[str, Any],
    updates: dict[str, Any],
    *,
    expected_fields: dict[str, Any] | None = None,
) -> None:
    try:
        changed = await job_store.update(
            job_id,
            updates,
            expected_status=job['status'],
            expected_created_at=job.get('created_at'),
            expected_fields=expected_fields,
        )
    except JobStoreError as exc:
        raise api_error(
            503, 'JOB_STORE_UNAVAILABLE', 'Unable to confirm job state transition'
        ) from exc
    if not changed:
        raise api_error(
            409, 'JOB_STATE_CONFLICT', 'Job state changed. Poll status before retrying.'
        )


@router.delete(
    '/{job_id}',
    summary='Cancel an active job or delete a finished job',
    response_model=JobDeleteResponse,
    response_model_exclude_none=True,
    description=(
        'Cancel queued, processing or paused work. The cancelled record is retained for polling '
        'and keeps its job ID reserved. Synthesis already in progress stops at a safe boundary. '
        'Deleting a completed or failed job removes its record and canonical local download.'
    ),
    responses={
        200: {'description': 'Job cancelled or deleted'},
        404: {'model': APIErrorResponse, 'description': 'No job found with the given ID'},
        409: {'model': APIErrorResponse, 'description': 'Job changed state during the operation'},
    },
)
async def delete_job(
    job_id: str = FastApiPath(..., pattern=r'^[a-zA-Z0-9_-]+$', max_length=200),
    cancel_only: bool = Query(False, description='Refuse to delete a finished job.'),
) -> dict[str, Any]:
    job_store = get_job_store()
    job = await _read_job(job_store, job_id)
    if not job:
        raise api_error(404, 'JOB_NOT_FOUND', 'Job not found')
    if job.get('article_sha256'):
        raise api_error(
            409, 'JOB_STATE_CONFLICT', 'Private narration requires operator reconciliation'
        )

    status = job['status']
    if status == 'cancelled':
        try:
            await run_in_threadpool(
                remove_local_download, OUTPUT_DIR, job_id, job.get('local_path')
            )
        except (OSError, ValueError) as exc:
            raise api_error(
                503, 'ARTIFACT_DELETE_FAILED', 'Unable to remove the local download'
            ) from exc
        return {'job_id': job_id, 'status': 'cancelled'}
    if status not in TERMINAL_STATES:
        updates = {
            'status': 'cancelled',
            'completed_at': time.time(),
            'text': None,
            'reference_transcript': None,
        }
        if job.get('verification'):
            updates['verification'] = {**job['verification'], 'status': 'skipped'}
        await _transition_job(job_store, job_id, job, updates)
        if status == 'processing' or job.get('paused_from') == 'processing':
            from app.core.tts_engine import get_tts_engine

            get_tts_engine().cancel_job(job_id)
        return {'job_id': job_id, 'status': 'cancelled'}

    if cancel_only:
        raise api_error(409, 'JOB_STATE_CONFLICT', 'Job already finished')
    cleanup_token = uuid.uuid4().hex
    claim = {
        'status': 'deleted',
        'created_at': job.get('created_at'),
        'cleanup_token': cleanup_token,
    }
    await _transition_job(
        job_store,
        job_id,
        job,
        {'status': 'deleted', 'cleanup_token': cleanup_token},
        expected_fields={'cleanup_token': None},
    )
    # An HTTP disconnect must not release the claim while filesystem
    # cleanup is still in progress.
    await asyncio.shield(_finish_terminal_delete(job_store, job_id, job.get('local_path'), claim))
    return {'job_id': job_id, 'status': 'deleted', 'message': f"Job '{job_id}' deleted"}


async def _finish_terminal_delete(
    job_store, job_id: str, local_path: str | None, claim: dict[str, Any]
) -> None:
    removed = False
    try:
        try:
            await run_in_threadpool(_remove_local_download, job_id, local_path)
        except (OSError, ValueError) as exc:
            raise api_error(
                503, 'ARTIFACT_DELETE_FAILED', 'Unable to remove the local download'
            ) from exc
        try:
            removed = await job_store.delete(job_id, expected_fields=claim)
        except JobStoreError as exc:
            raise api_error(503, 'JOB_STORE_UNAVAILABLE', 'Unable to confirm job deletion') from exc
        if not removed:
            raise api_error(
                409, 'JOB_STATE_CONFLICT', 'Job state changed. Poll status before retrying.'
            )
    finally:
        if not removed:
            try:
                await job_store.update(job_id, {'cleanup_token': None}, expected_fields=claim)
            except JobStoreError:
                logger.error(
                    'Unable to release cleanup claim for job "%s". Inspect job state.', job_id
                )


def _remove_local_download(job_id: str, local_path: str | None) -> None:
    remove_local_download(OUTPUT_DIR, job_id, local_path, allow_legacy=True)


# Default page size for /tts/jobs when the caller doesn't pass `?limit=`.
# Sized so a typical 25-post backfill batch (plus a handful of incidental
# Ghost-published jobs) fits in one response without pagination, but a
# pathological store of thousands doesn't blow the wire by accident.
# Clients that genuinely want everything pass `?limit=10000` explicitly,
# which is the upper bound enforced by the Query() validator.
_DEFAULT_LIST_LIMIT: int = 100

# Fields a client is allowed to sort by. Matches Redis-stored job fields with
# meaningful ordering. `id` is the dict key, not a stored field, so it's
# handled specially in the sort key function below.
_ALLOWED_SORT_FIELDS: frozenset[str] = frozenset(
    {
        'created_at',
        'started_at',
        'completed_at',
        'duration_seconds',
        'status',
        'id',
    }
)

# Durable-input fields written by /tts/generate so the orphan reaper can resume
# queued jobs after a restart. They are large (text can be 100+ KB) and never
# needed by API consumers, so they are stripped from /tts/jobs responses.
# StatusResponse already drops them via Pydantic `extra='ignore'`; the list
# response uses `dict[str, Any]` which doesn't filter, so we strip explicitly.
_DURABLE_INPUT_FIELDS: tuple[str, ...] = (
    'text',
    'gcs_object_path',
    'site_slug',
    'preserve_source_wording',
    'reference_transcript',
    'request_sha256',
    'paused_from',
    'local_path',
    'cleanup_token',
)


def _filter_sort_paginate_jobs(
    jobs: dict[str, dict[str, Any]],
    *,
    prefix: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    site_slug: Optional[str] = None,
    created_after: Optional[float] = None,
    created_before: Optional[float] = None,
    completed_after: Optional[float] = None,
    completed_before: Optional[float] = None,
    has_error: Optional[bool] = None,
    sort: str = '-created_at',
    limit: Optional[int] = None,
    offset: int = 0,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Filter, sort, and paginate the job dict in pure-function form.

    Returns ``(result_dict, total_before_pagination)``. Result dict insertion
    order reflects the requested sort. Each result-job dict is a fresh shallow
    copy with the durable-input fields removed — the input dict is not mutated.

    Raises:
        ValueError: if `sort` references an unknown field.
    """
    sort_field = sort[1:] if sort.startswith('-') else sort
    sort_desc = sort.startswith('-')
    if sort_field not in _ALLOWED_SORT_FIELDS:
        raise ValueError(
            f'Unknown sort field: {sort_field!r}. Allowed: {sorted(_ALLOWED_SORT_FIELDS)}'
        )

    statuses: Optional[set[str]] = (
        {s.strip() for s in status.split(',') if s.strip()} if status else None
    )
    q_lower = q.lower() if q else None

    # Build (job_id, job_data) tuples, applying every filter axis.
    items: list[tuple[str, dict[str, Any]]] = []
    for job_id, job_data in jobs.items():
        if prefix and not job_id.startswith(prefix):
            continue
        job_status = job_data.get('status')
        if statuses is not None and (job_status or '') not in statuses:
            continue
        if site_slug is not None and job_data.get('site_slug') != site_slug:
            continue
        if has_error is not None:
            err = job_data.get('error') or ''
            if has_error and not err:
                continue
            if not has_error and err:
                continue
        if q_lower is not None:
            err_lower = (job_data.get('error') or '').lower()
            if q_lower not in job_id.lower() and q_lower not in err_lower:
                continue
        if created_after is not None:
            ca = job_data.get('created_at')
            if ca is None or float(ca) < created_after:
                continue
        if created_before is not None:
            ca = job_data.get('created_at')
            if ca is None or float(ca) > created_before:
                continue
        if completed_after is not None:
            cb = job_data.get('completed_at')
            if cb is None or float(cb) < completed_after:
                continue
        if completed_before is not None:
            cb = job_data.get('completed_at')
            if cb is None or float(cb) > completed_before:
                continue
        items.append((job_id, job_data))

    # Sort. None-valued items are bucketed out and appended at the end so
    # they sort last regardless of direction (asc OR desc) — putting them
    # in a single sort key would have them flip ends with `reverse=True`,
    # so a malformed record missing `created_at` would dominate the top
    # of the default `-created_at` view. Bucketing keeps the user-visible
    # ordering of well-formed records stable.
    if sort_field == 'id':
        # job_id is the dict key — never None; no bucketing needed.
        items.sort(key=lambda item: item[0], reverse=sort_desc)
    else:
        non_none_items: list[tuple[str, dict[str, Any]]] = []
        none_items: list[tuple[str, dict[str, Any]]] = []
        for item in items:
            if item[1].get(sort_field) is None:
                none_items.append(item)
            else:
                non_none_items.append(item)
        non_none_items.sort(key=lambda item: item[1].get(sort_field), reverse=sort_desc)
        items = non_none_items + none_items

    total = len(items)

    # Paginate.
    if offset:
        items = items[offset:]
    if limit is not None:
        items = items[:limit]

    # Strip durable-input fields. Build fresh shallow copies so the in-memory
    # store fallback (which returns dict references rather than deep copies)
    # is not corrupted across requests.
    result_jobs: dict[str, dict[str, Any]] = {}
    for job_id, job_data in items:
        result_jobs[job_id] = {k: v for k, v in job_data.items() if k not in _DURABLE_INPUT_FIELDS}

    return result_jobs, total


@router.get(
    '/jobs',
    response_model=JobListResponse,
    summary='List, search, filter, sort, and paginate jobs',
    description=(
        'Returns jobs currently tracked in Redis, with their status and metadata. '
        'Jobs expire after the configured TTL (default 24 hours).\n\n'
        'All query parameters are optional; with no parameters the endpoint '
        'returns every job (sorted newest-first by `created_at`).\n\n'
        'Filters are AND-combined. Pagination is applied after filtering and '
        'sorting; `total` reflects the count after filtering, before pagination, '
        'so clients can iterate by varying `offset`.'
    ),
    responses={
        200: {'description': 'Jobs matching the filter, paginated and sorted'},
        422: {'description': 'Invalid query parameter (e.g. unknown sort field)'},
    },
)
async def list_jobs(
    prefix: Optional[str] = Query(
        None,
        description='Filter to job IDs that start with this prefix (e.g. `backfill-`).',
    ),
    status: Optional[str] = Query(
        None,
        description=(
            'Filter by status. Comma-separate for multiple values '
            '(e.g. `queued,processing`). Match is exact and case-sensitive.'
        ),
    ),
    q: Optional[str] = Query(
        None,
        description=(
            'Case-insensitive substring search across the `id` and `error` fields. '
            'Does not search the underlying article text (excluded for size + privacy).'
        ),
    ),
    site_slug: Optional[str] = Query(
        None,
        description='Filter by exact `site_slug` (e.g. `ghost-founderreality-com`).',
    ),
    created_after: Optional[float] = Query(
        None,
        description='Inclusive lower bound on `created_at` (Unix seconds).',
    ),
    created_before: Optional[float] = Query(
        None,
        description='Inclusive upper bound on `created_at` (Unix seconds).',
    ),
    completed_after: Optional[float] = Query(
        None,
        description='Inclusive lower bound on `completed_at` (Unix seconds).',
    ),
    completed_before: Optional[float] = Query(
        None,
        description='Inclusive upper bound on `completed_at` (Unix seconds).',
    ),
    has_error: Optional[bool] = Query(
        None,
        description='If true, only jobs with a non-empty `error` field. If false, only jobs without one.',
    ),
    sort: str = Query(
        '-created_at',
        description=(
            'Sort field, with optional `-` prefix for descending. '
            'Allowed: `created_at`, `started_at`, `completed_at`, '
            '`duration_seconds`, `status`, `id`. Default: `-created_at` (newest first).'
        ),
    ),
    limit: Optional[int] = Query(
        _DEFAULT_LIST_LIMIT,
        ge=1,
        le=10000,
        description=(
            f'Maximum jobs to return (default: {_DEFAULT_LIST_LIMIT}). '
            'The full filtered set may exceed this — check `total` in the '
            'response and iterate using `offset` if needed. Pass an explicit '
            '`limit=10000` for the previous unlimited-like behavior on stores '
            'up to ~10k jobs; that is the hard ceiling.'
        ),
    ),
    offset: int = Query(
        0,
        ge=0,
        description='Number of jobs to skip in the filtered+sorted set.',
    ),
) -> JobListResponse:
    """List TTS jobs with filter, sort, and pagination."""
    job_store = get_job_store()
    jobs = await job_store.list_all()

    try:
        result_jobs, total = _filter_sort_paginate_jobs(
            jobs,
            prefix=prefix,
            status=status,
            q=q,
            site_slug=site_slug,
            created_after=created_after,
            created_before=created_before,
            completed_after=completed_after,
            completed_before=completed_before,
            has_error=has_error,
            sort=sort,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return JobListResponse(
        total=total,
        limit=limit,
        offset=offset,
        jobs=result_jobs,
    )
