"""Exercise the real job runner with deterministic audio and fake synthesis."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.api.routes import tts as tts_api
from app.core.exceptions import ChunkExhaustedError, JobStoreError
from app.domains.job import checkpoints, runner, tts_job
from app.domains.job.store import JobStore, reap_orphaned_jobs
from app.models.schemas import GenerateRequest
from app.utils.text import clean_text_for_tts

ARTICLE = 'a' * 64
JOB = 'fixture-article'
SEGMENTS = [
    'The first sentence is ready.',
    'The next sentence is ready.',
    'This is the final sentence.',
]
SCRIPT = '\n\n'.join(SEGMENTS)


class WorkerInterrupted(BaseException):
    pass


@pytest.fixture
async def fixture(tmp_path, monkeypatch):
    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg required for real audio fixtures')
    sample = tmp_path / 'reference.wav'
    output_dir = tmp_path / 'output'
    output_dir.mkdir()
    await asyncio.to_thread(
        subprocess.run,
        [
            'ffmpeg',
            '-v',
            'error',
            '-f',
            'lavfi',
            '-i',
            'sine=frequency=440:duration=0.55',
            str(sample),
        ],
        check=True,
    )

    unexpected_calls = []
    redis_sockets = set()
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def forbid(*args, **kwargs):
        unexpected_calls.append((args, kwargs))
        raise AssertionError('External connection, publication, or LLM action')

    def permit_local_redis(method):
        def guarded(sock, address):
            if sock.family == socket.AF_UNIX and address in redis_sockets:
                return method(sock, address)
            return forbid(address)

        return guarded

    monkeypatch.setattr(socket.socket, 'connect', permit_local_redis(connect))
    monkeypatch.setattr(socket.socket, 'connect_ex', permit_local_redis(connect_ex))
    monkeypatch.setattr(tts_job, 'get_storage_backend', forbid)
    monkeypatch.setattr(tts_job, 'notify_job_completed', forbid)
    monkeypatch.setattr(tts_job, 'notify_job_failed', forbid)
    monkeypatch.setattr(tts_job, 'get_narration_strategy', forbid)
    monkeypatch.setattr(runner, 'OUTPUT_DIR', output_dir)
    monkeypatch.setattr(runner, 'STORAGE_BACKEND', 'local')
    monkeypatch.setattr(tts_api, 'OUTPUT_DIR', output_dir)
    monkeypatch.setattr('app.domains.job.store.OUTPUT_DIR', output_dir)
    monkeypatch.setattr(tts_api, 'PRIVATE_NARRATION_RESUME_ENABLED', True)
    monkeypatch.setattr(tts_api, 'STORAGE_BACKEND', 'local')
    monkeypatch.setattr('app.config.VOICE_SAMPLE_PATH', str(sample))
    monkeypatch.setattr('app.domains.voices.validate.validate_reference_wav', lambda _: [])
    monkeypatch.setattr('app.core.tts_engine.get_tts_engine', lambda: engine)
    engine = SimpleNamespace(
        is_ready=True,
        uncancel_job=Mock(),
        cancel_job=Mock(),
        reference_f0_for=lambda _: None,
    )
    monkeypatch.setattr(tts_job, 'get_studio_segment_words', lambda: 5)
    monkeypatch.setattr(
        'app.utils.text.split_into_large_segments', lambda text, size: text.split('\n\n')
    )
    monkeypatch.setattr(tts_job, 'get_effective_config', AsyncMock(return_value=({}, {})))
    monkeypatch.setattr('app.domains.enhancement.enhance_audio', lambda *_: None)
    monkeypatch.setattr(
        tts_job,
        'validate_audio_quality',
        lambda _: {
            'true_peak_dbfs': -6.0,
            'integrated_lufs': float(tts_job.TARGET_LUFS),
            'long_silence_gaps_count': 0,
        },
    )
    monkeypatch.setattr(tts_job, '_gpu_semaphore', None)
    store = JobStore()
    monkeypatch.setattr(tts_job, 'get_job_store', lambda: store)
    monkeypatch.setattr(runner, 'get_job_store', lambda: store)
    monkeypatch.setattr(tts_api, 'get_job_store', lambda: store)
    await store.create_if_not_exists(
        JOB,
        {
            'status': 'queued',
            'article_sha256': ARTICLE,
            'text': SCRIPT,
            'site_slug': 'founder-reality',
            'gcs_object_path': 'unused-by-private-jobs',
            'preserve_source_wording': True,
            'verified_clips': 0,
            'safe_to_resume': False,
        },
    )

    def synthesize_mp3(source, destination):
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', source, destination], check=True)
        return True

    calls = []
    behavior = {}

    async def synthesize(*, text, output_path, **kwargs):
        calls.append(text)
        if effect := behavior.get(text):
            await effect()
        shutil.copyfile(sample, output_path)
        return output_path, {}

    async def verify(paths, texts, *args, **kwargs):
        assert kwargs['require_wer_pass']
        if behavior.get('fail_transcript') == texts[0]:
            raise ChunkExhaustedError('Required transcript gate failed in fixture', chunk_idx=0)
        for index, text in enumerate(texts):
            kwargs['evidence'].record(index, text, 0.0)
        return paths

    async def synthesize_single(**kwargs):
        path, _ = await synthesize(**kwargs)
        return path

    monkeypatch.setattr(tts_job, 'synthesize_best_of_n_async', synthesize)
    monkeypatch.setattr(tts_job, 'synthesize_single_shot_async', synthesize_single)
    monkeypatch.setattr(tts_job, '_quality_check_and_resynthesize', verify)
    monkeypatch.setattr(tts_job, 'apply_final_mastering', synthesize_mp3)

    async def run(*, retry_after=None, article=ARTICLE, script=SCRIPT):
        await runner.run_tts_job(
            JOB,
            script,
            'unused-by-private-jobs',
            'founder-reality',
            True,
            article_sha256=article,
            retry_after=retry_after,
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            monkeypatch.setattr(tts_job, 'get_executor', lambda: executor)
            yield SimpleNamespace(
                run=run,
                store=store,
                calls=calls,
                behavior=behavior,
                sample=sample,
                output_dir=output_dir,
                engine=engine,
                redis_sockets=redis_sockets,
                run_dir=checkpoints.CheckpointRun(
                    output_dir, JOB, ARTICLE, SCRIPT, 'founder-reality'
                ).directory,
                texts=[clean_text_for_tts(segment) for segment in SEGMENTS],
            )
    finally:
        for directory in list(checkpoints._worker_locks):
            if directory.is_relative_to(tmp_path):
                checkpoints._worker_locks.pop(directory).close()
        assert not unexpected_calls


@pytest.mark.asyncio
async def test_ordinary_dispatch_cannot_adopt_private_job_with_the_same_id(fixture):
    await runner.run_tts_job(JOB, SCRIPT, 'ordinary.mp3', 'founder-reality', True)

    assert (await fixture.store.get(JOB))['status'] == 'queued'
    assert not (fixture.run_dir / 'attempt.json').exists()
    assert not fixture.calls


@pytest.mark.asyncio
async def test_restart_reuses_two_verified_clips_and_generates_only_one(fixture, monkeypatch):
    from app import main

    async def interrupt():
        raise WorkerInterrupted

    fixture.behavior[fixture.texts[2]] = interrupt
    with pytest.raises(WorkerInterrupted):
        await fixture.run()
    assert (await fixture.store.get(JOB))['status'] == 'processing'
    orphaned = await tts_api.get_status(JOB)
    assert orphaned.status == 'blocked'
    assert 'Worker state is unknown' in orphaned.error
    assert orphaned.safe_to_resume is False
    output_dir = fixture.output_dir
    monkeypatch.setattr(main, 'OUTPUT_DIR', output_dir)
    orphan_mp3 = output_dir / 'legacy-orphan.mp3'
    orphan_mp3.touch()
    work = output_dir / '.work'
    work.mkdir()
    staged = work / 'staged.wav'
    staged.touch()
    main._clean_output_directory()
    assert (fixture.run_dir / 'clip-0000.wav').is_file()
    assert orphan_mp3.exists()
    assert not staged.exists()
    assert await reap_orphaned_jobs(fixture.store) == {'held_private': 1}
    interrupted = await fixture.store.get(JOB)
    assert interrupted['status'] == 'blocked'
    assert interrupted['verified_clips'] == 2
    assert interrupted['safe_to_resume'] is False
    fixture.behavior.clear()
    fixture.calls.clear()
    first, second = BackgroundTasks(), BackgroundTasks()
    for tasks in (first, second):
        assert (await tts_api.resume_job(tasks, JOB)).status == 'admitting'
    await asyncio.gather(first(), second())
    ready = await fixture.store.get(JOB)
    assert ready['status'] == 'completed', ready
    assert ready['verified_clips'] == 3
    assert ready['reused_clips'] == 2
    assert ready['generated_clips'] == 1
    assert fixture.calls == fixture.texts[2:]
    mp3 = Path(ready['local_path'])
    assert ready['artifact_sha256'] == hashlib.sha256(mp3.read_bytes()).hexdigest()
    assert checkpoints.decode_audio(mp3, 'mp3', 5) > 1.5
    assert not ready.get('gcs_uri')
    assert (await tts_api.get_status(JOB)).status == 'completed'


@pytest.mark.asyncio
@pytest.mark.parametrize('unavailable', ['missing', 'corrupt'])
async def test_private_replay_blocks_when_completed_preview_is_unavailable(fixture, unavailable):
    await fixture.run()
    ready = await fixture.store.get(JOB)
    assert ready['status'] == 'completed'
    request = GenerateRequest(
        text=SCRIPT,
        job_id=JOB,
        site_slug='founder-reality',
        article_sha256=ARTICLE,
        preserve_source_wording=True,
    )
    tasks = BackgroundTasks()
    replay = await tts_api.generate(tasks, request)
    assert (replay.job_id, replay.status) == (JOB, 'completed')

    mp3 = Path(ready['local_path'])
    if unavailable == 'missing':
        mp3.unlink()
    else:
        mp3.write_bytes(b'changed after completion')
    status = await tts_api.get_status(JOB)
    assert status.status == 'blocked'
    assert status.artifact_sha256 is None
    assert status.safe_to_resume is False
    replay = await tts_api.generate(tasks, request)
    assert (replay.job_id, replay.status) == (JOB, 'blocked')
    assert not tasks.tasks
    with pytest.raises(HTTPException) as exc:
        await tts_api.download(JOB)
    assert exc.value.status_code == (410 if unavailable == 'missing' else 409)


@pytest.mark.asyncio
async def test_status_poll_cannot_drop_queued_retry(fixture, monkeypatch):
    read_job = fixture.store.get

    async def get_redis_snapshot(job_id, **kwargs):
        record = await read_job(job_id, **kwargs)
        return dict(record) if record is not None else None

    monkeypatch.setattr(fixture.store, 'get', get_redis_snapshot)
    fixture.behavior['fail_transcript'] = fixture.texts[1]
    await fixture.run()
    fixture.behavior.clear()
    fixture.calls.clear()
    tasks = BackgroundTasks()
    assert (await tts_api.resume_job(tasks, JOB)).status == 'admitting'

    poll_observed = Event()
    release_poll = Event()
    worker_lock = checkpoints.CheckpointRun.worker_lock

    @contextmanager
    def hold_any_poll_lock(self, create=True):
        with worker_lock(self, create=create) as lock:
            if not create:
                poll_observed.set()
                assert release_poll.wait(10)
            yield lock

    async def poll_status():
        try:
            return await tts_api.get_status(JOB)
        finally:
            poll_observed.set()

    monkeypatch.setattr(checkpoints.CheckpointRun, 'worker_lock', hold_any_poll_lock)
    poll = asyncio.create_task(poll_status())
    try:
        assert await asyncio.to_thread(poll_observed.wait, 5)
        await tasks()
    finally:
        release_poll.set()
        await poll

    status = await tts_api.get_status(JOB)
    assert status.status == 'completed'
    assert status.reused_clips == 1
    assert status.generated_clips == 2
    assert fixture.calls == fixture.texts[1:]


async def _failed_resume_fixture(fixture, monkeypatch, fault, prior_attempt):
    # Give the fixture a durable row epoch so replacing the row can be distinguished
    # from retrying the same request.
    await fixture.store.update(JOB, {'created_at': 123.0})
    fixture.behavior['fail_transcript'] = fixture.texts[1]
    for attempt in range(prior_attempt):
        await fixture.run(retry_after=attempt or None)
    fixture.behavior.clear()
    fixture.calls.clear()
    read_job = fixture.store.get
    update_job = fixture.store.update
    record = dict(await read_job(JOB, strict=True))
    assert record['status'] == 'blocked'
    assert record['private_attempt'] == prior_attempt

    attempt = prior_attempt + 1
    checkpoint = checkpoints.CheckpointRun(
        fixture.output_dir, JOB, ARTICLE, SCRIPT, 'founder-reality'
    )
    injection = SimpleNamespace(fired=False, offline=False)

    async def get(job, *, strict=False):
        receipt = checkpoint.read_attempt()
        if (
            not injection.fired
            and fault == 'strict_read'
            and strict
            and receipt
            and receipt['attempt'] == attempt
        ):
            injection.fired = injection.offline = True
        if injection.offline:
            assert strict
            raise JobStoreError('Injected Redis read failure during retry admission')
        row = await read_job(job, strict=strict)
        return dict(row) if row is not None else None

    async def update(job, data, **guards):
        if (
            not injection.fired
            and data.get('status') == 'queued'
            and data.get('private_attempt') == attempt
        ):
            assert checkpoint.read_attempt()['attempt'] == attempt
            injection.fired = True
            if fault == 'cas_false':
                # A foreign epoch claimed the row between the strict read and CAS.
                assert await update_job(job, {'created_at': 124.0})
                assert not await update_job(job, data, **guards)
                return False
            if fault == 'lost_ack':
                assert await update_job(job, data, **guards)
            else:
                assert fault == 'no_commit'
            injection.offline = True
            raise JobStoreError('Injected Redis write failure during retry admission')
        return await update_job(job, data, **guards)

    monkeypatch.setattr(fixture.store, 'get', get)
    monkeypatch.setattr(fixture.store, 'update', update)
    return checkpoint, injection, read_job, update_job, record


@pytest.mark.asyncio
@pytest.mark.parametrize('prior_attempt', [1, 2])
@pytest.mark.parametrize('fault', ['no_commit', 'lost_ack', 'cas_false', 'strict_read'])
async def test_resume_admission_failure_recovers(fixture, monkeypatch, fault, prior_attempt):
    checkpoint, injection, read_job, update_job, before = await _failed_resume_fixture(
        fixture, monkeypatch, fault, prior_attempt
    )

    tasks = BackgroundTasks()
    accepted = await tts_api.resume_job(tasks, JOB)
    assert len(tasks.tasks) == 1
    await tasks()
    assert injection.fired
    assert not fixture.calls
    assert not checkpoint.worker_is_active()
    receipt = checkpoint.read_attempt()
    assert receipt['attempt'] == prior_attempt + 1

    raw = await read_job(JOB, strict=True)
    if fault == 'lost_ack':
        assert (raw['status'], raw['private_attempt']) == ('queued', prior_attempt + 1)
        assert raw['created_at'] == before['created_at']
    elif fault == 'cas_false':
        assert raw == {**before, 'created_at': 124.0}
    else:
        assert raw == before

    if injection.offline or fault == 'cas_false':
        status = await tts_api.get_status(JOB)
        assert status.status == 'blocked'
        assert 'Worker state is unknown' in status.error
        assert status.safe_to_resume is False
        assert status.artifact is None
        retry = BackgroundTasks()
        with pytest.raises(HTTPException) as rejected:
            await tts_api.resume_job(retry, JOB)
        assert rejected.value.status_code == 409
        assert not retry.tasks
    injection.offline = False
    if fault == 'cas_false':
        # Restore the original row identity. The foreign epoch was not overwritten.
        assert await update_job(JOB, {'created_at': before['created_at']})

    exhausted = prior_attempt == 2
    status = await tts_api.get_status(JOB)
    assert status.status == ('stopped' if exhausted else 'blocked')
    assert status.safe_to_resume is not exhausted
    assert status.artifact is None and status.artifact_sha256 is None
    assert 'outcome' in receipt and 'reaped' not in receipt
    raw = dict(await read_job(JOB, strict=True))
    await reap_orphaned_jobs(fixture.store)
    assert await read_job(JOB, strict=True) == raw
    checkpoint.mark_reaped()
    assert checkpoint.read_attempt() == receipt
    assert accepted.status == 'admitting'

    first, duplicate = BackgroundTasks(), BackgroundTasks()
    if exhausted:
        assert 'attempt limit reached' in status.error
        with pytest.raises(HTTPException) as rejected:
            await tts_api.resume_job(first, JOB)
        assert rejected.value.status_code == 409
        assert not first.tasks
        assert checkpoint.read_attempt() == receipt
        assert not fixture.calls
        return

    for retry in (first, duplicate):
        assert (await tts_api.resume_job(retry, JOB)).status == 'admitting'
    await asyncio.gather(first(), duplicate())
    finished = await tts_api.get_status(JOB)
    assert finished.status == 'completed'
    assert finished.reused_clips == 1
    assert finished.artifact_sha256
    assert fixture.calls == fixture.texts[1:]
    assert checkpoint.read_attempt()['attempt'] == checkpoints.MAX_PRIVATE_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.parametrize('prior_attempt', [1, 2])
async def test_resume_admission_outcome_write_failure_requires_reaping(
    fixture, monkeypatch, prior_attempt
):
    checkpoint, injection, _, _, _ = await _failed_resume_fixture(
        fixture, monkeypatch, 'no_commit', prior_attempt
    )

    def unavailable(self, outcome):
        raise OSError('Injected local outcome write failure')

    tasks = BackgroundTasks()
    await tts_api.resume_job(tasks, JOB)
    with monkeypatch.context() as patch:
        patch.setattr(checkpoints.CheckpointRun, 'record_outcome', unavailable)
        await tasks()
    assert injection.fired
    injection.offline = False
    receipt = checkpoint.read_attempt()
    assert receipt['attempt'] == prior_attempt + 1
    assert 'outcome' not in receipt and 'reaped' not in receipt
    assert not checkpoint.worker_is_active()
    status = await tts_api.get_status(JOB)
    assert 'Worker state is unknown' in status.error
    assert not status.safe_to_resume
    retry = BackgroundTasks()
    with pytest.raises(HTTPException) as rejected:
        await tts_api.resume_job(retry, JOB)
    assert rejected.value.status_code == 409
    assert not retry.tasks and not fixture.calls

    checkpoint.mark_reaped()
    if prior_attempt == 2:
        assert checkpoint.read_attempt() == receipt
        with pytest.raises(HTTPException) as rejected:
            await tts_api.resume_job(retry, JOB)
        assert rejected.value.status_code == 409
        assert not retry.tasks and not fixture.calls
    else:
        assert checkpoint.read_attempt() == {**receipt, 'reaped': True}
        assert (await tts_api.resume_job(retry, JOB)).status == 'admitting'
        await retry()
        assert (await tts_api.get_status(JOB)).status == 'completed'
        assert fixture.calls == fixture.texts[1:]


@pytest.mark.asyncio
async def test_prior_blocked_redis_record_cannot_authorize_newer_unknown_attempt(fixture):
    fixture.behavior['fail_transcript'] = fixture.texts[1]
    await fixture.run()
    assert (await fixture.store.get(JOB))['safe_to_resume'] is True

    checkpoint = checkpoints.CheckpointRun(
        fixture.output_dir, JOB, ARTICLE, SCRIPT, 'founder-reality'
    )
    with checkpoint.claim(retry_after=1):
        assert checkpoint.attempt == 2
    status = await tts_api.get_status(JOB)
    assert status.status == 'blocked'
    assert status.safe_to_resume is False
    assert 'Worker state is unknown' in status.error

    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as rejected:
        await tts_api.resume_job(tasks, JOB)
    assert rejected.value.status_code == 409
    assert not tasks.tasks


@pytest.mark.asyncio
async def test_stale_resume_cannot_reopen_completed_attempt(fixture, monkeypatch):
    fixture.behavior['fail_transcript'] = fixture.texts[1]
    await fixture.run()
    stale = await tts_api._read_current_job(JOB)
    assert stale['status'] == 'blocked'
    fixture.behavior.clear()
    await fixture.run(retry_after=1)
    assert (await tts_api.get_status(JOB)).status == 'completed'
    expected_calls = fixture.calls.copy()

    tasks = BackgroundTasks()
    with monkeypatch.context() as patch:
        patch.setattr(tts_api, '_read_current_job', AsyncMock(return_value=stale))
        with pytest.raises(HTTPException) as rejected:
            await tts_api.resume_job(tasks, JOB)
    assert rejected.value.status_code == 409
    assert 'Previous attempt changed' in rejected.value.detail
    assert not tasks.tasks

    # Even an already dispatched task with the current attempt number must
    # reject a completed outcome inside the worker's own lock.
    await fixture.run(retry_after=2)
    assert fixture.calls == expected_calls
    status = await tts_api.get_status(JOB)
    assert status.status == 'completed'
    assert json.loads((fixture.run_dir / 'attempt.json').read_text())['attempt'] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'invalid', ['corrupt_audio', 'wrong_article', 'wrong_voice', 'failed_transcript']
)
async def test_invalid_clip_is_not_reused(fixture, invalid):
    fixture.behavior['fail_transcript'] = fixture.texts[2]
    await fixture.run()
    assert (await fixture.store.get(JOB))['status'] == 'blocked'
    first_receipt = fixture.run_dir / 'clip-0000.json'
    assert not (fixture.run_dir / 'clip-0002.json').exists()
    if invalid == 'corrupt_audio':
        (fixture.run_dir / 'clip-0000.wav').write_bytes(b'corrupt audio')
    else:
        receipt = json.loads(first_receipt.read_text())
        field = {
            'wrong_article': 'article',
            'wrong_voice': 'profile',
            'failed_transcript': 'verification',
        }[invalid]
        assert field in receipt
        receipt[field] = 'invalid'
        first_receipt.write_text(json.dumps(receipt))
    fixture.behavior.clear()
    fixture.calls.clear()
    await fixture.run(retry_after=1, article='b' * 64)
    await fixture.run(retry_after=1, script=SCRIPT + '\n')
    assert fixture.calls == []
    await fixture.run(retry_after=1)
    status = await fixture.store.get(JOB)
    assert status['status'] == 'completed', status
    assert status['reused_clips'] == 1
    assert status['generated_clips'] == 2
    assert fixture.calls == [fixture.texts[0], fixture.texts[2]]


@pytest.mark.asyncio
async def test_legacy_clips_without_language_are_preserved_and_regenerated(fixture):
    fixture.behavior['fail_transcript'] = fixture.texts[1]
    await fixture.run()

    profile = fixture.run_dir / 'profile.json'
    profile.write_text(json.dumps({'sha256': json.loads(profile.read_text())['sha256']}))
    old_clip = fixture.run_dir / 'clip-0000.json'
    old_receipt = json.loads(old_clip.read_text())
    old_receipt.pop('language')
    old_clip.write_text(json.dumps(old_receipt))
    old_audio = (fixture.run_dir / 'clip-0000.wav').read_bytes()
    fixture.behavior.clear()
    fixture.calls.clear()

    await fixture.run(retry_after=1)

    status = await tts_api.get_status(JOB)
    assert status.status == 'completed'
    assert status.reused_clips == 0
    assert status.generated_clips == 3
    assert fixture.calls == fixture.texts
    assert json.loads(old_clip.read_text()) == old_receipt
    assert (fixture.run_dir / 'clip-0000.wav').read_bytes() == old_audio
    new_receipt = json.loads((fixture.run_dir / 'clip-v2-0000.json').read_text())
    assert new_receipt['language'] == tts_job.TTS_LANGUAGE


@pytest.mark.asyncio
async def test_legacy_completed_preview_downloads_with_its_stored_checksum(fixture):
    await fixture.run()
    receipt_path = fixture.run_dir / 'attempt.json'
    receipt = json.loads(receipt_path.read_text())
    checksum = receipt['outcome']['artifact_sha256']
    receipt['outcome'].pop('artifact')
    receipt['outcome'].pop('verification')
    receipt_path.write_text(json.dumps(receipt))

    status = await tts_api.get_status(JOB)
    assert status.status == 'completed'
    assert status.artifact_sha256 == checksum
    assert status.artifact is None
    assert status.verification is None
    response = await tts_api.download(JOB)
    try:
        assert response.headers['etag'] == f'"{checksum}"'
        assert hashlib.file_digest(response._audio, 'sha256').hexdigest() == checksum
    finally:
        response._audio.close()


@pytest.mark.asyncio
async def test_slow_processing_transition_cannot_start_voice_snapshot(fixture, monkeypatch):
    monotonic = 0.0
    write = fixture.store.update
    registry = Mock()

    async def slow_processing(job_id, changes, **kwargs):
        nonlocal monotonic
        result = await write(job_id, changes, **kwargs)
        if changes.get('status') == 'processing':
            monotonic = 2.0
        return result

    monkeypatch.setattr(
        checkpoints,
        'time',
        SimpleNamespace(time=checkpoints.time.time, monotonic=lambda: monotonic),
    )
    monkeypatch.setattr(tts_job, 'MAX_JOB_DURATION_SECONDS', 1)
    monkeypatch.setattr(tts_job, 'get_voice_registry', registry)
    monkeypatch.setattr(fixture.store, 'update', slow_processing)

    await fixture.run()

    registry.assert_not_called()
    assert not fixture.calls
    assert (await fixture.store.get(JOB))['status'] == 'stopped'


@pytest.mark.asyncio
async def test_slow_status_read_cannot_dispatch_clip_after_deadline(fixture, monkeypatch):
    monotonic = 0.0
    starting_synthesis = False
    read_job = fixture.store.get
    restore_clip = checkpoints.CheckpointRun.restore_clip

    def observe_clip(*args, **kwargs):
        nonlocal starting_synthesis
        starting_synthesis = True
        return restore_clip(*args, **kwargs)

    async def slow_status(job_id, **kwargs):
        nonlocal monotonic
        result = await read_job(job_id, **kwargs)
        if starting_synthesis:
            monotonic = 2.0
        return result

    monkeypatch.setattr(
        checkpoints,
        'time',
        SimpleNamespace(time=checkpoints.time.time, monotonic=lambda: monotonic),
    )
    monkeypatch.setattr(tts_job, 'MAX_JOB_DURATION_SECONDS', 1)
    monkeypatch.setattr(checkpoints.CheckpointRun, 'restore_clip', observe_clip)
    monkeypatch.setattr(fixture.store, 'get', slow_status)

    await fixture.run()

    assert starting_synthesis
    assert fixture.calls == []
    assert (await read_job(JOB))['status'] == 'stopped'


@pytest.mark.asyncio
async def test_timeout_keeps_verified_clip_and_holds_uncertain_worker(fixture, monkeypatch):
    async def hang():
        await asyncio.Future()

    monkeypatch.setattr(tts_job, 'MAX_JOB_DURATION_SECONDS', 1)
    fixture.behavior[fixture.texts[1]] = hang
    await fixture.run()
    stopped = await fixture.store.get(JOB)
    assert stopped['status'] == 'stopped', stopped
    assert stopped['verified_clips'] == 1
    assert 'runtime limit reached' in stopped['error']
    assert stopped['safe_to_resume'] is False
    message = (await tts_api.get_status(JOB)).model_dump()
    assert message['job_id'] == JOB
    assert message['verified_clips'] == 1
    assert message['safe_to_resume'] is False
    with pytest.raises(HTTPException) as exc:
        await tts_api.resume_job(BackgroundTasks(), JOB)
    assert exc.value.status_code == 409
    assert fixture.calls == fixture.texts[:2]
    fixture.engine.cancel_job.assert_called_once_with(JOB)
    fixture.behavior.clear()
    await fixture.run(retry_after=1)
    assert fixture.calls == fixture.texts[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize('persist_outcome', [True, False])
async def test_redis_outage_during_timeout_write_keeps_job_held(
    fixture, monkeypatch, persist_outcome
):
    redis_server = shutil.which('redis-server')
    if not redis_server:
        pytest.skip('redis-server required for process-level outage test')

    if not persist_outcome:

        def fail_outcome(self, outcome):
            raise OSError('Synthetic failure persisting the local outcome')

        monkeypatch.setattr(checkpoints.CheckpointRun, 'record_outcome', fail_outcome)

    segment_started = asyncio.Event()

    async def hang():
        segment_started.set()
        await asyncio.Future()

    fixture.behavior[fixture.texts[1]] = hang
    monkeypatch.setattr(tts_job, 'MAX_JOB_DURATION_SECONDS', 2)

    with tempfile.TemporaryDirectory(prefix='gnr-', dir='/tmp') as directory:
        redis_socket = Path(directory) / 'r.sock'
        fixture.redis_sockets.add(str(redis_socket))
        worker = None
        server = None

        async def start_redis():
            process = await asyncio.to_thread(
                subprocess.Popen,
                [
                    redis_server,
                    '--port',
                    '0',
                    '--unixsocket',
                    str(redis_socket),
                    '--unixsocketperm',
                    '700',
                    '--dir',
                    directory,
                    '--save',
                    '',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            async def wait_for_socket():
                while not redis_socket.exists() and process.poll() is None:
                    await asyncio.sleep(0.01)

            try:
                await asyncio.wait_for(wait_for_socket(), 5)
                assert process.poll() is None
            except BaseException:
                process.kill()
                await asyncio.to_thread(process.wait, 5)
                raise
            return process

        async def stop_redis(process):
            process.terminate()
            await asyncio.to_thread(process.wait, 5)
            redis_socket.unlink(missing_ok=True)

        try:
            initial = await fixture.store.get(JOB)
            server = await start_redis()
            await fixture.store.initialize(f'unix://{redis_socket}')
            assert fixture.store.use_redis
            fixture.store.memory_store.clear()
            assert await fixture.store.create_if_not_exists(JOB, initial, durable=True)
            mirrored_statuses = []
            update = fixture.store.update

            async def track_status_write(job_id, changes, **kwargs):
                mirrored_statuses.append(changes.get('status'))
                return await update(job_id, changes, **kwargs)

            monkeypatch.setattr(fixture.store, 'update', track_status_write)
            worker = asyncio.create_task(fixture.run())
            await asyncio.wait_for(segment_started.wait(), 5)
            assert (await fixture.store.get(JOB))['status'] == 'processing'
            await fixture.store.redis_client.save()
            await stop_redis(server)
            server = None
            await asyncio.wait_for(worker, 5)
            assert await fixture.store.get(JOB) is None
            assert ('stopped' in mirrored_statuses) == persist_outcome
            offline = await tts_api.get_status(JOB)
            assert offline.status == 'blocked'
            assert offline.safe_to_resume is False
            # Reopen the same persisted Redis image. Its terminal write was lost.
            server = await start_redis()
            assert (await fixture.store.get(JOB))['status'] == 'processing'
            status = await tts_api.get_status(JOB)
            assert status.safe_to_resume is False
            assert status.verified_clips == 1
            if persist_outcome:
                assert status.status == 'stopped'
                assert (
                    status.error
                    == 'Application runtime limit reached; reconcile after worker restart'
                )
            else:
                assert status.status == 'blocked'
                assert 'Worker state is unknown' in status.error

            tasks = BackgroundTasks()
            replay = await tts_api.generate(
                tasks,
                GenerateRequest(
                    text=SCRIPT,
                    job_id=JOB,
                    site_slug='founder-reality',
                    article_sha256=ARTICLE,
                    preserve_source_wording=True,
                ),
            )
            assert replay.status == status.status
            with pytest.raises(HTTPException) as conflict:
                await tts_api.resume_job(tasks, JOB)
            assert conflict.value.status_code == 409
            assert not tasks.tasks
            assert fixture.calls == fixture.texts[:2]
        finally:
            if worker and not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if fixture.store.redis_client:
                await fixture.store.redis_client.aclose()
            if server:
                await stop_redis(server)


@pytest.mark.asyncio
@pytest.mark.parametrize('persist_outcome', [True, False])
async def test_queued_job_holds_after_worker_loses_redis(fixture, monkeypatch, persist_outcome):
    redis_down = False
    original_get = fixture.store.get
    original_update = fixture.store.update

    async def get(job, **kwargs):
        if redis_down:
            assert kwargs['strict']
            raise JobStoreError('Injected Redis outage after admission')
        return await original_get(job, **kwargs)

    async def update(job, data, **kwargs):
        nonlocal redis_down
        if data.get('status') == 'processing':
            redis_down = True
        if not redis_down:
            return await original_update(job, data, **kwargs)
        return False

    monkeypatch.setattr(fixture.store, 'get', get)
    monkeypatch.setattr(fixture.store, 'update', update)
    if not persist_outcome:

        def fail_outcome(self, outcome):
            raise OSError('The local outcome write failed')

        monkeypatch.setattr(checkpoints.CheckpointRun, 'record_outcome', fail_outcome)

    await fixture.run()
    assert redis_down
    redis_down = False
    assert (await original_get(JOB))['status'] == 'queued'
    assert not fixture.calls
    status = await tts_api.get_status(JOB)
    assert status.status == 'blocked'
    assert 'Worker state is unknown' in status.error
    assert status.verified_clips == 0
    assert status.safe_to_resume is False
    if persist_outcome:
        checkpoint = checkpoints.CheckpointRun(
            fixture.output_dir, JOB, ARTICLE, SCRIPT, 'founder-reality'
        )
        receipt = checkpoint.read_attempt()
        assert receipt['outcome']['_worker_state_unknown'] is True
        await reap_orphaned_jobs(fixture.store)
        assert checkpoint.read_attempt() == receipt

    tasks = BackgroundTasks()
    replay = await tts_api.generate(
        tasks,
        GenerateRequest(
            text=SCRIPT,
            job_id=JOB,
            site_slug='founder-reality',
            article_sha256=ARTICLE,
            preserve_source_wording=True,
        ),
    )
    assert replay.status == 'blocked'
    with pytest.raises(HTTPException) as rejected:
        await tts_api.resume_job(tasks, JOB)
    assert rejected.value.status_code == 409
    assert not tasks.tasks


@pytest.mark.asyncio
async def test_expired_local_attempt_overrides_queued_redis_with_worker_lock_held(fixture):
    attempt = checkpoints.CheckpointRun(fixture.output_dir, JOB, ARTICLE, SCRIPT, 'founder-reality')
    with attempt.claim(None):
        attempt.start_processing(0)
        assert (await fixture.store.get(JOB))['status'] == 'queued'
        status = await tts_api.get_status(JOB)
        assert status.status == 'blocked'
        assert 'Worker state is unknown' in status.error
        assert status.safe_to_resume is False


@pytest.mark.asyncio
async def test_attempt_limit(fixture):
    fixture.behavior['fail_transcript'] = fixture.texts[1]
    await fixture.run()
    await fixture.run(retry_after=1)
    await fixture.run(retry_after=2)
    await fixture.run(retry_after=3)
    status = await fixture.store.get(JOB)
    assert status['status'] == 'stopped', status
    assert status['verified_clips'] == 1
    assert 'attempt limit reached' in status['error']
    assert status['safe_to_resume'] is False
    assert fixture.calls.count(fixture.texts[0]) == 1
    assert fixture.calls.count(fixture.texts[1]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('master', ['missing', 'garbage', 'short_but_playable'])
async def test_partial_or_undecodable_mp3_cannot_be_ready(fixture, monkeypatch, master):
    def incomplete(source, destination):
        if master == 'garbage':
            Path(destination).write_bytes(b'not an MP3')
        if master == 'short_but_playable':
            subprocess.run(
                ['ffmpeg', '-v', 'error', '-i', source, '-t', '0.3', destination],
                check=True,
            )
        return True

    monkeypatch.setattr(tts_job, 'apply_final_mastering', incomplete)
    await fixture.run()
    status = await fixture.store.get(JOB)
    assert status['status'] == 'blocked', status
    assert status['verified_clips'] == 3
    assert not status.get('artifact_sha256')
    assert not (fixture.run_dir / 'preview.mp3').exists()


@pytest.mark.asyncio
async def test_private_admission_holds_without_redis_and_replays_same_request(fixture, monkeypatch):
    async def submit(text=SCRIPT):
        tasks = BackgroundTasks()
        response = await tts_api.generate(
            tasks,
            GenerateRequest(
                text=text,
                job_id='fixture-admission',
                site_slug='founder-reality',
                article_sha256=ARTICLE,
                preserve_source_wording=True,
            ),
        )
        return response, tasks.tasks

    with pytest.raises(HTTPException) as unavailable:
        await submit()
    assert unavailable.value.status_code == 503
    # Fake only durable admission. Existing JobStore regressions cover Redis CAS.
    create = fixture.store.create_if_not_exists

    async def admit(job, data, *, durable=False):
        assert durable
        return await create(job, data)

    monkeypatch.setattr(fixture.store, 'create_if_not_exists', admit)
    first, second = await asyncio.gather(submit(), submit())
    assert first[0].job_id == second[0].job_id == 'fixture-admission'
    assert len(first[1]) + len(second[1]) == 1
    with pytest.raises(HTTPException) as conflict:
        await submit(SCRIPT + '\n')
    assert conflict.value.status_code == 409
    assert (await tts_api.get_status(first[0].job_id)).status == 'blocked'
    [task] = first[1] + second[1]
    await task()
    assert (await tts_api.get_status(first[0].job_id)).status == 'completed'


@pytest.mark.asyncio
async def test_legacy_submission_cannot_reclaim_private_job_id_during_redis_outage(fixture):
    job_id = 'fixture-cross-mode'
    fixture.store.use_redis = True
    redis = AsyncMock()
    redis.get.return_value = None
    redis.set.side_effect = [True, ConnectionError('Redis offline'), None]
    fixture.store.redis_client = redis
    request = GenerateRequest(text=SCRIPT, job_id=job_id, site_slug='founder-reality')
    private = request.model_copy(
        update={'preserve_source_wording': True, 'article_sha256': ARTICLE}
    )
    private_tasks = BackgroundTasks()
    assert (await tts_api.generate(private_tasks, private)).status == 'queued'
    durable = redis.set.await_args.args[1]
    assert len(private_tasks.tasks) == 1
    assert not checkpoints.CheckpointRun(
        fixture.output_dir, job_id, ARTICLE, SCRIPT, 'founder-reality'
    ).attempt_file.exists()

    legacy_tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as unavailable:
        await tts_api.generate(legacy_tasks, request)
    assert unavailable.value.status_code == 503
    assert not legacy_tasks.tasks
    assert job_id not in fixture.store.memory_store

    redis.get.return_value = durable
    with pytest.raises(HTTPException) as conflict:
        await tts_api.generate(legacy_tasks, request)
    assert conflict.value.status_code == 409
    assert not legacy_tasks.tasks


@pytest.mark.asyncio
async def test_lost_admission_acknowledgment_reports_unknown_without_scheduling(fixture):
    job_id = 'fixture-lost-admission'
    fixture.store.use_redis = True
    redis = AsyncMock()
    redis.get.return_value = None
    redis.set.side_effect = [ConnectionError('Redis committed but acknowledgment was lost'), None]
    fixture.store.redis_client = redis
    request = GenerateRequest(
        text=SCRIPT,
        job_id=job_id,
        site_slug='founder-reality',
        article_sha256=ARTICLE,
        preserve_source_wording=True,
    )

    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as unavailable:
        await tts_api.generate(tasks, request)
    assert unavailable.value.status_code == 503
    assert not tasks.tasks

    redis.get.return_value = redis.set.await_args.args[1]
    status = await tts_api.get_status(job_id)
    assert status.status == 'blocked'
    assert 'Worker state is unknown' in status.error
    assert status.safe_to_resume is False
    assert (await tts_api.generate(tasks, request)).status == 'blocked'
    with pytest.raises(HTTPException) as rejected:
        await tts_api.resume_job(tasks, job_id)
    assert rejected.value.status_code == 409
    assert not tasks.tasks


def test_worker_process_exit_releases_reconciliation_lock(tmp_path):
    run_dir = checkpoints.CheckpointRun(tmp_path, JOB, ARTICLE, SCRIPT, 'site')
    child_code = """
import sys
import time
from pathlib import Path
from app.domains.job.checkpoints import CheckpointRun

with CheckpointRun(Path(sys.argv[1]), *sys.argv[2:]).claim(None):
    print('claimed', flush=True)
    time.sleep(5)
"""
    with subprocess.Popen(
        [sys.executable, '-c', child_code, str(tmp_path), JOB, ARTICLE, SCRIPT, 'site'],
        stdout=subprocess.PIPE,
        text=True,
    ) as worker:
        try:
            assert worker.stdout.readline().strip() == 'claimed'
            with pytest.raises(checkpoints.CheckpointConflict, match='still owns'):
                run_dir.reconcile(1)
        finally:
            worker.kill()
            worker.wait(timeout=5)
    assert run_dir.reconcile(1) == 1
