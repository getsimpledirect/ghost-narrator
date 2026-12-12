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
Job runner for TTS job orchestration.

This module provides the main entry point for executing TTS jobs,
orchestrating the complete pipeline from narration through synthesis,
concatenation, mastering, and storage.
"""

# The actual job implementation is in app/domains/job/tts_job.py
# This module provides the main entry point for backward compatibility

import asyncio
import logging

from app.config import OUTPUT_DIR, STORAGE_BACKEND
from app.core.exceptions import JobStoreError
from app.domains.job.checkpoints import (
    CheckpointConflict,
    CheckpointRun,
    NarrationStopped,
    admission_fence,
)
from app.domains.job.state import TERMINAL_STATES
from app.domains.job.store import get_job_store
from app.domains.job.tts_job import run_tts_job as _run_tts_job

__all__ = ['run_tts_job']


async def _admit_attempt(store, job_id, checkpoints, previous, binding):
    # Re-read while holding the attempt lock, then fence the write against that
    # same Redis epoch, status, attempt and request.
    job = await store.get(job_id, strict=True)
    if (
        not job
        or admission_fence(job) != previous
        or any(job.get(field) != value for field, value in binding.items())
    ):
        raise CheckpointConflict('Worker job record changed before attempt admission')
    if not await store.update(
        job_id,
        {
            'status': 'queued',
            'private_attempt': checkpoints.attempt,
            'artifact': None,
            'artifact_sha256': None,
            'verification': {'mode': 'verified', 'status': 'pending'},
            'error': None,
            'safe_to_resume': False,
            'verified_clips': 0,
            'reused_clips': None,
            'generated_clips': None,
            'completed_at': None,
            '_worker_state_unknown': False,
            'local_path': None,
        },
        expected_status=previous['status'],
        expected_fields={
            **binding,
            'created_at': previous['created_at'],
            'private_attempt': previous['private_attempt'],
        },
    ):
        raise CheckpointConflict('Worker job record changed during attempt admission')
    return job


async def run_tts_job(
    job_id: str,
    text: str,
    gcs_object_path: str,
    site_slug: str = 'site',
    preserve_source_wording: bool = False,
    *,
    article_sha256: str | None = None,
    retry_after: int | None = None,
) -> None:
    """
    Execute the complete TTS pipeline.

    This is a delegation wrapper that forwards to the underlying
    implementation in app.domains.job.tts_job.

    Args:
        job_id: Unique identifier for tracking and file storage.
        text: The raw article text content to be narrated and synthesized.
        gcs_object_path: The target destination path in the GCS bucket.
        site_slug: Site identifier for storage path organization.
        preserve_source_wording: Bypass LLM rewriting and synthesize the input exactly.

    Raises:
        JobDeletedError: If the job is removed by a user during processing.
        RuntimeError: For fatal pipeline initialization or processing failures.
    """
    args = (job_id, text, gcs_object_path, site_slug, preserve_source_wording)
    if article_sha256 is None:
        await _run_tts_job(*args)
        return

    if not preserve_source_wording or STORAGE_BACKEND != 'local':
        raise ValueError('Resumable narration requires source-preserving mode and local storage')
    checkpoints = CheckpointRun(OUTPUT_DIR, job_id, article_sha256, text, site_slug)
    store = get_job_store()
    try:
        job = await store.get(job_id, strict=True)
        binding = {'article_sha256': article_sha256, 'text': text, 'site_slug': site_slug}
        if (
            not job
            or job.get('status') in TERMINAL_STATES
            or any(job.get(field) != value for field, value in binding.items())
        ):
            raise CheckpointConflict('Worker job record does not match the dispatched request')
        previous = admission_fence(job)
        with checkpoints.claim(retry_after, job=job):
            try:
                admitted = await _admit_attempt(store, job_id, checkpoints, previous, binding)
            except (CheckpointConflict, JobStoreError):
                # No synthesis has started. Persist the failed claim without
                # writing to a Redis row whose state might have changed.
                checkpoints.record_admission_failure(previous)
                raise
            try:
                await _run_tts_job(*args, checkpoints=checkpoints, admitted_job=admitted)
            except asyncio.CancelledError:
                checkpoints.uncertain = True
                raise
    except (CheckpointConflict, JobStoreError, OSError, NarrationStopped) as exc:
        # A racing request may already own or have completed this job. Never
        # overwrite its status from the losing background task.
        logging.getLogger(__name__).warning(
            'Private narration dispatch for job "%s" could not proceed (%s).',
            job_id,
            type(exc).__name__,
        )
