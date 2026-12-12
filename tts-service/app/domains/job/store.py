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
Job storage domain.

Provides a unified interface for job storage with Redis as primary
backend and in-memory fallback for development/resilience.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

import redis.asyncio as redis
from redis.exceptions import WatchError

from app.config import ARTIFACT_DIR_NAME, OUTPUT_DIR, REDIS_JOB_TTL, REDIS_URL
from app.core.exceptions import JobStoreError
from app.domains.job.checkpoints import CheckpointConflict, CheckpointRun
from app.domains.job.state import MAX_RESUME_ATTEMPTS, TERMINAL_STATES
from app.domains.voices.registry import get_voice_registry

logger = logging.getLogger(__name__)


def remove_local_download(
    output_dir: Path, job_id: str, local_path: str | None, *, allow_legacy: bool = False
) -> None:
    if not local_path:
        return
    root = output_dir.resolve()
    path = Path(local_path)
    directory = path.parent.resolve()
    if directory == root and path.name == f'{job_id}.mp3':
        if allow_legacy:
            path.unlink(missing_ok=True)
        return
    if not (
        directory == root / ARTIFACT_DIR_NAME
        and path.name.startswith(f'{job_id}-')
        and path.suffix == '.mp3'
    ):
        raise ValueError('Invalid canonical download path')
    path.unlink(missing_ok=True)


def _matches_fields(job: dict[str, Any], expected: dict[str, Any] | None) -> bool:
    return not expected or all(job.get(key) == value for key, value in expected.items())


async def _remove_terminal_temporary_voice(job_id: str, job: dict[str, Any]) -> None:
    if job.get('temporary_voice') is not True or job.get('status') not in TERMINAL_STATES:
        return
    try:
        await asyncio.to_thread(
            get_voice_registry().delete_temporary_profile, job_id, job.get('voice_profile')
        )
    except (OSError, ValueError):
        logger.error(
            'Could not remove the temporary voice WAV for job "%s". Check the job and voice volume.',
            job_id,
        )


class JobStore:
    """
    Abstraction layer for job storage with Redis primary and in-memory fallback.

    This class provides a unified interface for storing, retrieving, and managing
    TTS job data. It attempts to use Redis as the primary storage backend, with
    automatic fallback to in-memory storage if Redis is unavailable.

    Attributes:
        use_redis: Whether Redis is currently being used.
        redis_client: The async Redis client (if connected).
        memory_store: In-memory fallback storage.
        lock: Async lock for thread-safe memory operations.
    """

    def __init__(self) -> None:
        """Initialize JobStore with default settings."""
        self.use_redis: bool = False
        self.redis_client: Optional[redis.Redis] = None
        self.memory_store: dict[str, dict[str, Any]] = {}
        self.lock: asyncio.Lock = asyncio.Lock()
        self._initialized: bool = False
        self._max_memory_jobs: int = 1000
        self._memory_job_ttl: int = 3600

    async def initialize(self, redis_url: Optional[str] = None) -> None:
        """
        Initialize Redis connection with fallback to in-memory.

        Args:
            redis_url: Optional Redis URL. Defaults to REDIS_URL from config.
        """
        if self._initialized:
            logger.debug('JobStore already initialized')
            return

        url = redis_url or REDIS_URL

        try:
            self.redis_client = redis.from_url(
                url,
                encoding='utf-8',
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
            )
            await self.redis_client.ping()
            self.use_redis = True
            self._initialized = True
            logger.info('Redis connected successfully - using persistent job storage')
        except Exception as exc:
            logger.warning(
                f'Redis connection failed: {exc}. '
                'Using in-memory storage (jobs will be lost on restart)'
            )
            self.use_redis = False
            self.redis_client = None
            self._initialized = True

    def _make_serializable(self, job_data: dict[str, Any]) -> dict[str, Any]:
        """
        Convert job data to JSON-serializable format.

        Args:
            job_data: The job data dictionary to convert.

        Returns:
            A dictionary with all values converted to JSON-serializable types.
        """
        serializable_data: dict[str, Any] = {}

        for key, value in job_data.items():
            if isinstance(value, (str, int, float, bool, type(None))):
                serializable_data[key] = value
            elif isinstance(value, (list, dict)):
                serializable_data[key] = value
            else:
                serializable_data[key] = str(value)

        return serializable_data

    def _cleanup_expired_memory_jobs(self) -> None:
        """Remove expired entries from the memory store."""
        now = time.time()
        expired_keys = [
            key
            for key, entry in self.memory_store.items()
            if isinstance(entry, dict) and 'expires_at' in entry and entry['expires_at'] < now
        ]
        for key in expired_keys:
            del self.memory_store[key]
        if expired_keys:
            logger.debug(f'Cleaned up {len(expired_keys)} expired memory store entries')

    async def set(self, job_id: str, job_data: dict[str, Any]) -> None:
        """
        Store job data with TTL.

        Args:
            job_id: The unique job identifier.
            job_data: Dictionary containing job data.

        Raises:
            ValueError: If job_id is empty or job_data is not a dict.
        """
        if not job_id:
            raise ValueError('job_id cannot be empty')
        if not isinstance(job_data, dict):
            raise ValueError(f'job_data must be a dict, got {type(job_data)}')

        serializable_data = self._make_serializable(job_data)

        if self.use_redis and self.redis_client:
            try:
                await self.redis_client.setex(
                    f'job:{job_id}',
                    REDIS_JOB_TTL,
                    json.dumps(serializable_data, default=str),
                )
                return
            except Exception as exc:
                logger.error(
                    f'Redis set failed for job {job_id}: {exc}. '
                    'Using in-memory fallback for this operation (Redis connection preserved)'
                )
                # Do NOT permanently disable Redis — this may be a transient error.
                # Fall through to memory store for this write only.

        async with self.lock:
            self.memory_store[job_id] = {
                'data': serializable_data,
                'expires_at': time.time() + self._memory_job_ttl,
            }

    async def get(self, job_id: str, *, strict: bool = False) -> Optional[dict[str, Any]]:
        """
        Retrieve job data.

        Args:
            job_id: The unique job identifier.

        Returns:
            Job data dictionary if found, None otherwise.
        """
        if self.use_redis and self.redis_client:
            try:
                data = await self.redis_client.get(f'job:{job_id}')
                if data:
                    return json.loads(data)
                return None
            except Exception as exc:
                if strict:
                    raise JobStoreError('Job state is temporarily unavailable') from exc
                logger.error(f'Redis get failed for job {job_id}: {exc}. Checking memory')
                async with self.lock:
                    self._cleanup_expired_memory_jobs()
                    entry = self.memory_store.get(job_id)
                    if entry and isinstance(entry, dict) and 'data' in entry:
                        return entry['data']
                    return None

        async with self.lock:
            self._cleanup_expired_memory_jobs()
            entry = self.memory_store.get(job_id)
            if entry and isinstance(entry, dict) and 'data' in entry:
                return entry['data']
            return None

    async def exists(self, job_id: str) -> bool:
        """
        Check if job exists.

        Args:
            job_id: The unique job identifier.

        Returns:
            True if job exists, False otherwise.
        """
        if self.use_redis and self.redis_client:
            try:
                exists = await self.redis_client.exists(f'job:{job_id}')
                return bool(exists)
            except Exception as exc:
                logger.error(f'Redis exists failed for job {job_id}: {exc}. Checking memory')
                async with self.lock:
                    self._cleanup_expired_memory_jobs()
                    return job_id in self.memory_store

        async with self.lock:
            self._cleanup_expired_memory_jobs()
            return job_id in self.memory_store

    async def create_if_not_exists(
        self, job_id: str, job_data: dict[str, Any], *, durable: bool = False
    ) -> bool:
        """
        Atomically create a job if it does not already exist.

        Args:
            job_id: The unique job identifier.
            job_data: Dictionary containing initial job data.

        Returns:
            True if created, False if it already existed.
        """
        if not job_id:
            raise ValueError('job_id cannot be empty')

        serializable_data = self._make_serializable(job_data)

        if self.use_redis and self.redis_client:
            try:
                # Use SET NX EX for atomic create-with-TTL (avoids setnx+expire race)
                created = await self.redis_client.set(
                    f'job:{job_id}',
                    json.dumps(serializable_data, default=str),
                    nx=True,
                    ex=REDIS_JOB_TTL,
                )
                return created is not None
            except Exception as exc:
                # SET may have succeeded before the reply was lost. Another
                # submission has to reconcile against the same authoritative store.
                raise JobStoreError('Unable to confirm job submission') from exc

        if durable:
            raise JobStoreError('Durable job admission requires Redis')

        async with self.lock:
            if job_id in self.memory_store:
                return False
            # Evict oldest entry if at capacity
            if len(self.memory_store) >= self._max_memory_jobs:
                oldest = next(iter(self.memory_store))
                del self.memory_store[oldest]
                logger.warning(
                    f'Memory store at capacity ({self._max_memory_jobs}), '
                    f'evicted oldest job: {oldest}'
                )
            self.memory_store[job_id] = {
                'data': serializable_data,
                'expires_at': time.time() + self._memory_job_ttl,
            }
            return True

    async def update(
        self,
        job_id: str,
        updates: dict[str, Any],
        *,
        expected_status: str | None = None,
        expected_created_at: float | None = None,
        expected_fields: dict[str, Any] | None = None,
    ) -> bool:
        """
        Update job data atomically.

        Args:
            job_id: The unique job identifier.
            updates: Dictionary of fields to update.
        """
        if not updates:
            return False

        serializable_updates = self._make_serializable(updates)

        if self.use_redis and self.redis_client:
            try:
                key = f'job:{job_id}'
                # Merge with Python JSON so Redis Lua cannot turn empty JSON
                # arrays in verification evidence into objects.
                for _ in range(5):
                    try:
                        async with self.redis_client.pipeline() as pipe:
                            await pipe.watch(key)
                            data = await pipe.get(key)
                            if data is None:
                                return False
                            decoded = json.loads(data)
                            if (
                                (
                                    expected_status is not None
                                    and decoded.get('status') != expected_status
                                )
                                or (
                                    expected_created_at is not None
                                    and decoded.get('created_at') != expected_created_at
                                )
                                or not _matches_fields(decoded, expected_fields)
                            ):
                                return False
                            decoded.update(serializable_updates)
                            pipe.multi()
                            pipe.set(key, json.dumps(decoded, default=str), ex=REDIS_JOB_TTL)
                            await pipe.execute()
                            await _remove_terminal_temporary_voice(job_id, decoded)
                            return True
                    except WatchError:
                        continue
                raise JobStoreError('Job state changed repeatedly')
            except Exception as exc:
                if (
                    expected_status is not None
                    or expected_created_at is not None
                    or expected_fields is not None
                ):
                    raise JobStoreError('Unable to confirm job state transition') from exc
                logger.error(
                    f'Redis update failed: {exc}. Falling back to non-atomic memory update'
                )
                # Fallback to in-memory

        async with self.lock:
            self._cleanup_expired_memory_jobs()
            entry = self.memory_store.get(job_id)
            if entry is None:
                logger.warning(f'Cannot update non-existent job in memory: {job_id}')
                return False
            job_data = entry.get('data', entry)
            if (
                (expected_status is not None and job_data.get('status') != expected_status)
                or (
                    expected_created_at is not None
                    and job_data.get('created_at') != expected_created_at
                )
                or not _matches_fields(job_data, expected_fields)
            ):
                return False
            job_data.update(serializable_updates)
            self.memory_store[job_id] = {
                'data': job_data,
                'expires_at': time.time() + self._memory_job_ttl,
            }
        await _remove_terminal_temporary_voice(job_id, job_data)
        return True

    async def delete(self, job_id: str, *, expected_fields: dict[str, Any] | None = None) -> bool:
        """Delete a job, optionally verifying its identity atomically."""
        if self.use_redis and self.redis_client:
            try:
                key = f'job:{job_id}'
                if expected_fields is None:
                    return bool(await self.redis_client.delete(key))
                for _ in range(5):
                    try:
                        async with self.redis_client.pipeline() as pipe:
                            await pipe.watch(key)
                            data = await pipe.get(key)
                            if data is None or not _matches_fields(
                                json.loads(data), expected_fields
                            ):
                                return False
                            pipe.multi()
                            pipe.delete(key)
                            result = await pipe.execute()
                            return bool(result[0])
                    except WatchError:
                        continue
                raise JobStoreError('Job state changed repeatedly')
            except Exception as exc:
                if expected_fields is not None:
                    raise JobStoreError('Unable to confirm job deletion') from exc
                logger.error(f'Redis delete failed for job {job_id}: {exc}. Deleting from memory')

        async with self.lock:
            self._cleanup_expired_memory_jobs()
            entry = self.memory_store.get(job_id)
            if entry is None or not _matches_fields(entry.get('data', entry), expected_fields):
                return False
            del self.memory_store[job_id]
            return True

    async def list_all(self) -> dict[str, dict[str, Any]]:
        """
        List all jobs.

        Returns:
            Dictionary mapping job_id to job data.
        """
        if self.use_redis and self.redis_client:
            try:
                jobs: dict[str, dict[str, Any]] = {}
                cursor = 0
                while True:
                    cursor, keys = await self.redis_client.scan(cursor, match='job:*', count=100)
                    if keys:
                        values = await self.redis_client.mget(*keys)
                        for key, data in zip(keys, values):
                            if data:
                                job_id = key.replace('job:', '', 1)
                                jobs[job_id] = json.loads(data)
                    if cursor == 0:
                        break
                return jobs
            except Exception as exc:
                logger.error(f'Redis list failed: {exc}. Returning memory store')
                async with self.lock:
                    self._cleanup_expired_memory_jobs()
                    return {
                        k: v['data'] if isinstance(v, dict) and 'data' in v else v
                        for k, v in self.memory_store.items()
                    }

        async with self.lock:
            self._cleanup_expired_memory_jobs()
            return {
                k: v['data'] if isinstance(v, dict) and 'data' in v else v
                for k, v in self.memory_store.items()
            }

    async def count(self) -> int:
        """
        Get the total number of jobs.

        Returns:
            Number of jobs in the store.
        """
        if self.use_redis and self.redis_client:
            try:
                count = 0
                cursor = 0
                while True:
                    cursor, keys = await self.redis_client.scan(cursor, match='job:*', count=100)
                    count += len(keys)
                    if cursor == 0:
                        break
                return count
            except Exception as exc:
                logger.error(f'Redis count failed: {exc}. Counting memory store')
                async with self.lock:
                    self._cleanup_expired_memory_jobs()
                    return len(self.memory_store)

        async with self.lock:
            self._cleanup_expired_memory_jobs()
            return len(self.memory_store)

    async def close(self) -> None:
        """Close Redis connection and cleanup resources."""
        if self.redis_client:
            try:
                await self.redis_client.close()
                logger.info('Redis connection closed')
            except Exception as exc:
                logger.error(f'Error closing Redis connection: {exc}')
            finally:
                self.redis_client = None
                self.use_redis = False

        self._initialized = False

    @property
    def storage_type(self) -> str:
        """Get the current storage backend type."""
        return 'redis' if self.use_redis else 'memory'


# Global singleton instance
_job_store: Optional[JobStore] = None


def get_job_store() -> JobStore:
    """
    Get the global JobStore singleton instance.

    Returns:
        The JobStore singleton instance.
    """
    global _job_store
    if _job_store is None:
        _job_store = JobStore()
    return _job_store


async def initialize_job_store(redis_url: Optional[str] = None) -> JobStore:
    """
    Initialize the global JobStore instance.

    Args:
        redis_url: Optional Redis URL.

    Returns:
        The initialized JobStore instance.
    """
    store = get_job_store()
    await store.initialize(redis_url)
    return store


async def _mark_orphaned(
    job_store: JobStore,
    job_id: str,
    original_status: str,
    reason: str,
) -> None:
    """Mark a single orphan as failed with diagnostic context.

    Per-record errors are caught and logged so one bad record doesn't
    block the rest of the reaper from running.
    """
    try:
        existing = await job_store.get(job_id) or {}
        started_at = existing.get('started_at') or existing.get('created_at') or time.time()
        verification = existing.get('verification')
        updates = {
            'status': 'failed',
            'text': None,
            'reference_transcript': None,
            'error': reason,
            'error_code': 'JOB_INTERRUPTED',
            'processing_seconds': time.time() - started_at if existing.get('started_at') else None,
            'completed_at': time.time(),
            'duration_seconds': time.time() - started_at,
        }
        if verification and verification.get('mode') == 'verified':
            updates['verification'] = {**verification, 'status': 'unavailable'}
        await job_store.update(job_id, updates, expected_status=original_status)
    except Exception as exc:
        logger.warning('Failed to mark orphan %s (was %s): %s', job_id, original_status, exc)


async def _scheduled_resume(
    job_id: str,
    text: str,
    gcs_object_path: str,
    site_slug: str,
    preserve_source_wording: bool,
) -> None:
    """Run a recovered job with the persisted inputs."""
    # Local import to avoid circular: store -> tts_job -> ... -> store.
    from app.domains.job.runner import run_tts_job

    # The runner owns the bounded wait for model readiness.
    await run_tts_job(
        job_id,
        text,
        gcs_object_path,
        site_slug,
        preserve_source_wording,
    )


async def reap_orphaned_jobs(job_store: JobStore) -> dict[str, int]:
    """At startup, resume queued jobs and fail mid-pipeline orphans.

    Single-container deployment assumption: this process is the sole worker.
    Any non-terminal job at startup is an orphan from a previous process
    that died before the job reached a terminal state. The work-in-progress
    state of a `processing` or `paused` job (segment WAVs, decoded audio
    buffers, in-memory async tasks) lived only in the previous process's
    memory and cannot be resumed; those must be marked failed. A `queued`
    job still has its inputs durable in Redis (after the schema change in
    /tts/generate) so it can be re-scheduled cleanly.

    Safe by construction: this runs inside FastAPI's lifespan startup,
    which completes before any request handler is registered — no new
    jobs can be created during reaper execution.

    Returns: counts by action, e.g.
        {"resumed": 2, "failed_processing": 1, "failed_paused": 0,
         "failed_legacy_queued": 0, "failed_resume_budget_exceeded": 0}
    """
    counts: defaultdict[str, int] = defaultdict(int)

    try:
        jobs = await job_store.list_all()
    except Exception as exc:
        logger.warning('Reaper could not list jobs (continuing startup): %s', exc)
        return {}

    if not jobs:
        return {}

    for job_id, job_data in jobs.items():
        status = job_data.get('status')
        if job_data.get('article_sha256'):
            if status in ('admitting', 'queued', 'processing', 'paused'):
                try:
                    checkpoint = CheckpointRun(
                        OUTPUT_DIR,
                        job_id,
                        job_data['article_sha256'],
                        job_data['text'],
                        job_data['site_slug'],
                    )
                    receipt = await asyncio.to_thread(checkpoint.mark_reaped)
                    outcome = receipt.get('outcome') if receipt else None
                    if isinstance(outcome, dict) and '_admission' in outcome:
                        # Keep the Redis fence that identifies a lost admission acknowledgment.
                        continue
                    if await job_store.update(
                        job_id,
                        {
                            'status': 'blocked',
                            'error': 'Worker interrupted; reconcile the previous attempt before explicit resume',
                            'safe_to_resume': False,
                        },
                        expected_status=status,
                        expected_created_at=job_data.get('created_at'),
                    ):
                        counts['held_private'] += 1
                except (CheckpointConflict, JobStoreError, OSError, KeyError):
                    logger.warning('Private job "%s" still needs attempt reconciliation.', job_id)
            continue
        await _remove_terminal_temporary_voice(job_id, job_data)
        if status == 'cancelled' and job_data.get('local_path'):
            try:
                await asyncio.to_thread(
                    remove_local_download, OUTPUT_DIR, job_id, job_data['local_path']
                )
            except (OSError, ValueError):
                logger.error(
                    'Unable to clean up the cancelled download for job "%s". Retry cancellation.',
                    job_id,
                )
            continue
        if status == 'deleted' and (token := job_data.get('cleanup_token')):
            # Startup runs after the former worker has exited. Make its
            # interrupted cleanup retryable without releasing a newer claim.
            try:
                if await job_store.update(
                    job_id,
                    {'cleanup_token': None},
                    expected_status='deleted',
                    expected_fields={'cleanup_token': token},
                ):
                    counts['released_cleanup_claims'] += 1
            except JobStoreError:
                logger.warning('Unable to release cleanup claim for job "%s".', job_id)
            continue
        if not status or status in TERMINAL_STATES:
            continue

        if status == 'queued':
            text = job_data.get('text')
            gcs_path = job_data.get('gcs_object_path')
            site_slug = job_data.get('site_slug', 'site')
            preserve_source_wording = bool(job_data.get('preserve_source_wording', False))
            resume_count = int(job_data.get('resume_count', 0) or 0)

            if not text or not gcs_path:
                # Pre-durable-queue record (created before this commit) has
                # no recoverable inputs in Redis. Mark failed so the
                # backfill discovery step re-triggers it.
                await _mark_orphaned(
                    job_store,
                    job_id,
                    status,
                    reason='legacy queued: no durable inputs in Redis',
                )
                counts['failed_legacy_queued'] += 1
                continue

            if not job_data.get('voice_reference_id'):
                await _mark_orphaned(
                    job_store,
                    job_id,
                    status,
                    reason='Legacy queued job has no pinned voice reference. Submit with a new job ID.',
                )
                counts['failed_voice_unbound'] += 1
                continue

            if resume_count >= MAX_RESUME_ATTEMPTS:
                await _mark_orphaned(
                    job_store,
                    job_id,
                    status,
                    reason=f'exceeded resume budget ({MAX_RESUME_ATTEMPTS} attempts)',
                )
                counts['failed_resume_budget_exceeded'] += 1
                continue

            try:
                if not await job_store.update(
                    job_id, {'resume_count': resume_count + 1}, expected_status='queued'
                ):
                    continue
            except Exception as exc:
                logger.warning(
                    'Failed to bump resume_count for %s; skipping resume: %s',
                    job_id,
                    exc,
                )
                counts['failed_resume_count_update'] += 1
                continue

            asyncio.create_task(
                _scheduled_resume(
                    job_id,
                    text,
                    gcs_path,
                    site_slug,
                    preserve_source_wording,
                ),
                name=f'resume-{job_id}',
            )
            counts['resumed'] += 1
        else:
            # processing, paused, or any other non-terminal transient state
            await _mark_orphaned(
                job_store,
                job_id,
                status,
                reason=f'TTS service restarted while job was {status}',
            )
            counts[f'failed_{status}'] += 1

    return dict(counts)
