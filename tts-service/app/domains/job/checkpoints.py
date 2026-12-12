"""Durable clip receipts for one source-preserving job on a private local worker."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from app.config import PRIVATE_NARRATION_DIR

MAX_PRIVATE_ATTEMPTS = 3
VERIFICATION = 'strict-transcript-and-decode-v1'

# Status observes claims in this process without competing for the file lock.
# Keep an uncertain claim's lock open until the process exits, since a cancelled
# coroutine may leave an executor thread using the GPU.
_worker_locks: dict[Path, BinaryIO] = {}


class CheckpointConflict(RuntimeError):
    """The previous attempt must be reconciled before running again."""


class WorkerBusy(CheckpointConflict):
    """A worker owns the attempt lock."""


class WorkerStateUnknown(CheckpointConflict):
    """The worker lost authoritative job state and requires reconciliation."""


class NarrationStopped(RuntimeError):
    """The application deadline or attempt budget was reached."""


def sha256_file(path: Path) -> str:
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def admission_fence(job: dict) -> dict:
    return {key: job.get(key) for key in ('created_at', 'status', 'private_attempt')}


def admission_matches(receipt: dict | None, job: dict) -> bool:
    """Match the row before admission or the queued write whose acknowledgment was lost."""
    outcome = receipt.get('outcome') if receipt else None
    if not isinstance(outcome, dict) or '_admission' not in outcome:
        return True
    previous = outcome['_admission']
    current = admission_fence(job)
    if not isinstance(previous, dict) or previous.keys() != current.keys():
        return False
    return current == previous or current == {
        **previous,
        'status': 'queued',
        'private_attempt': receipt['attempt'],
    }


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace(path: Path, write) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            _sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def _write_json(path: Path, value: dict) -> None:
    _replace(path, lambda handle: handle.write(json.dumps(value, sort_keys=True).encode()))


def decode_audio(path: Path, audio_format: str, timeout: float) -> float:
    """Require a nonempty decoded audio stream, including the end of the file."""
    if not path.is_file() or not path.stat().st_size:
        raise RuntimeError('Audio file is missing or empty')
    if timeout <= 0:
        raise NarrationStopped('Application runtime limit reached')
    # Stream decoded samples to a null sink. The progress pipe reports whether
    # any samples made it through, even for containers with an empty stream.
    try:
        result = subprocess.run(
            [
                'ffmpeg',
                '-nostdin',
                '-v',
                'error',
                '-xerror',
                '-err_detect',
                'explode',
                '-f',
                audio_format,
                '-i',
                str(path),
                '-map',
                '0:a:0',
                '-progress',
                'pipe:1',
                '-f',
                'null',
                '-',
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise NarrationStopped(
            'Application runtime limit reached during full audio decode'
        ) from exc
    progress = result.stdout.decode('ascii', errors='replace').splitlines()
    duration = max(
        (
            int(line[12:])
            for line in progress
            if line.startswith('out_time_us=') and line[12:].isdigit()
        ),
        default=0,
    )
    if result.returncode or result.stderr or 'progress=end' not in progress or not duration:
        raise RuntimeError('Full audio decode failed')
    return duration / 1_000_000


class CheckpointRun:
    def __init__(self, output: Path, job_id: str, article_sha256: str, text: str, site: str):
        self.directory = output / PRIVATE_NARRATION_DIR / sha256_text(job_id)
        self.request = {'article': article_sha256, 'script': sha256_text(text), 'site': site}
        self.attempt_file = self.directory / 'attempt.json'
        self.attempt = 0
        self.profile = ''
        self.language: str | None = None
        self._clip_prefix = 'clip'
        self.uncertain = False
        self.deadline = float('inf')

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise NarrationStopped('Application runtime limit reached')
        return remaining

    def read_attempt(self) -> dict | None:
        try:
            receipt = json.loads(self.attempt_file.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise CheckpointConflict('Previous attempt receipt is unreadable') from exc
        if (
            not isinstance(receipt, dict)
            or receipt.get('request') != self.request
            or type(receipt.get('attempt')) is not int
            or not 1 <= receipt['attempt'] <= MAX_PRIVATE_ATTEMPTS
        ):
            raise CheckpointConflict('Previous attempt does not match the exact narration request')
        return receipt

    def _open_attempt(self) -> dict:
        receipt = self.read_attempt()
        if not receipt or receipt['attempt'] != self.attempt:
            raise CheckpointConflict('The worker no longer owns this attempt receipt')
        if 'outcome' in receipt:
            raise CheckpointConflict('The attempt already has a terminal outcome')
        return receipt

    def start_processing(self, timeout: float) -> None:
        receipt = self._open_attempt()
        self.deadline = time.monotonic() + timeout
        _write_json(self.attempt_file, {**receipt, 'deadline_at': time.time() + timeout})

    def record_outcome(self, outcome: dict) -> None:
        receipt = self._open_attempt()
        _write_json(self.attempt_file, {**receipt, 'outcome': outcome})

    def record_admission_failure(self, previous: dict) -> None:
        """Record a claimed attempt that stopped before synthesis could start."""
        exhausted = self.attempt >= MAX_PRIVATE_ATTEMPTS
        self.record_outcome(
            {
                'status': 'stopped' if exhausted else 'blocked',
                'error': (
                    'Narration attempt limit reached before synthesis.'
                    if exhausted
                    else 'Attempt was not admitted. Resume explicitly after verifying job state.'
                ),
                'safe_to_resume': not exhausted,
                'verified_clips': 0,
                'artifact_sha256': None,
                'completed_at': time.time(),
                '_admission': previous,
            }
        )

    def worker_is_active(self) -> bool:
        return self.directory in _worker_locks

    @contextmanager
    def worker_lock(self, create: bool = True):
        import fcntl

        if create:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            lock = (self.directory / 'worker.lock').open('ab' if create else 'rb')
        except FileNotFoundError:
            if create or self.attempt_file.exists():
                raise CheckpointConflict('Previous attempt is missing its worker lock')
            yield
            return
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise WorkerBusy('Previous worker still owns the narration attempt') from exc
            yield lock
        finally:
            if _worker_locks.get(self.directory) is not lock:
                lock.close()

    def _check_retry(
        self, expected_attempt: int, *, require_authority: bool = False, job: dict | None = None
    ) -> int:
        receipt = self.read_attempt()
        previous = receipt['attempt'] if receipt else 0
        if previous != expected_attempt:
            raise CheckpointConflict('Previous attempt changed. Inspect status before retrying.')
        if receipt and 'outcome' in receipt:
            outcome = receipt['outcome']
            if (
                not isinstance(outcome, dict)
                or outcome.get('status') not in ('blocked', 'stopped')
                or outcome.get('_worker_state_unknown')
            ):
                raise CheckpointConflict('Previous attempt does not allow a retry')
        if job is not None and not admission_matches(receipt, job):
            raise CheckpointConflict('Job state no longer matches the failed admission')
        if previous >= MAX_PRIVATE_ATTEMPTS:
            raise NarrationStopped('Narration attempt limit reached')
        if require_authority and (
            receipt is None or ('outcome' not in receipt and receipt.get('reaped') is not True)
        ):
            raise CheckpointConflict('Worker state is unknown. Reconcile before retrying.')
        return previous

    def reconcile(self, expected_attempt: int, *, require_authority: bool = False) -> int:
        with self.worker_lock(create=False):
            return self._check_retry(expected_attempt, require_authority=require_authority)

    def mark_reaped(self) -> dict | None:
        with self.worker_lock(create=False):
            receipt = self.read_attempt()
            if receipt and 'outcome' not in receipt and receipt['attempt'] < MAX_PRIVATE_ATTEMPTS:
                receipt = {**receipt, 'reaped': True}
                _write_json(self.attempt_file, receipt)
            return receipt

    @contextmanager
    def claim(self, retry_after: int | None, *, job: dict | None = None):
        with self.worker_lock() as lock:
            _worker_locks[self.directory] = lock
            try:
                previous = self._check_retry(
                    retry_after or 0, require_authority=retry_after is not None, job=job
                )
                self.attempt = previous + 1
                _write_json(self.attempt_file, {'request': self.request, 'attempt': self.attempt})
                if previous:
                    shutil.rmtree(self.directory / f'work-{previous}', ignore_errors=True)
                self.work = self.directory / f'work-{self.attempt}'
                yield
            finally:
                if not self.uncertain:
                    del _worker_locks[self.directory]

    def pin_profile(self, profile: dict, *, language: str | None = None) -> None:
        self.profile = sha256_text(json.dumps(profile, sort_keys=True, allow_nan=False))
        path = self.directory / 'profile.json'
        legacy = {'sha256': self.profile}
        binding = dict(legacy)
        saved = json.loads(path.read_text()) if path.exists() else None
        if language is not None:
            binding['language'] = language
            if saved in (legacy, {**binding, 'legacy_clips': True}):
                # Older receipts never bound the synthesis language. Keep
                # them available for reconciliation and cache new clips separately.
                self._clip_prefix = 'clip-v2'
                binding['legacy_clips'] = True
        if saved is not None and saved not in (legacy, binding):
            raise CheckpointConflict(
                'Narration profile changed; reconcile the original worker profile'
            )
        if saved != binding:
            _write_json(path, binding)
        self.language = language

    def _clip(self, index: int, text: str) -> tuple[Path, Path, dict]:
        audio = self.directory / f'{self._clip_prefix}-{index:04d}.wav'
        receipt = {
            **self.request,
            'profile': self.profile,
            'segment': index,
            'text': sha256_text(text),
            'verification': VERIFICATION,
        }
        if self.language is not None:
            receipt['language'] = self.language
        return audio, audio.with_suffix('.json'), receipt

    def restore_clip(self, index: int, text: str, destination: Path, timeout: float) -> bool:
        audio, receipt_path, expected = self._clip(index, text)
        try:
            if json.loads(receipt_path.read_text()) != {**expected, 'audio': sha256_file(audio)}:
                return False
            decode_audio(audio, 'wav', timeout)
            shutil.copyfile(audio, destination)  # consistency checks may edit the copy
            return True
        except NarrationStopped:
            raise
        except (OSError, ValueError, RuntimeError):
            return False

    def save_clip(self, index: int, text: str, source: Path, timeout: float) -> None:
        audio, receipt_path, expected = self._clip(index, text)
        decode_audio(source, 'wav', timeout)

        def copy(handle):
            with source.open('rb') as verified:
                shutil.copyfileobj(verified, handle)

        _replace(audio, copy)
        _write_json(receipt_path, {**expected, 'audio': sha256_file(audio)})

    def finish(self, source: Path, raw_wav: Path) -> tuple[Path, str]:
        expected = decode_audio(raw_wav, 'wav', self.remaining())
        actual = decode_audio(source, 'mp3', self.remaining())
        if abs(actual - expected) > 0.1:
            raise RuntimeError('Decoded MP3 duration does not match the assembled audio')
        checksum = sha256_file(source)
        destination = self.directory / 'preview.mp3'
        os.chmod(source, 0o600)
        with source.open('rb') as handle:
            os.fsync(handle.fileno())
        os.replace(source, destination)
        _sync_directory(self.directory)
        return destination, checksum
