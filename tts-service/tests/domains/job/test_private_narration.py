"""Exercise the real job runner with deterministic audio and fake synthesis."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.api.routes import tts as tts_api
from app.core.exceptions import ChunkExhaustedError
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
    subprocess.run(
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

    def forbid(*args, **kwargs):
        unexpected_calls.append((args, kwargs))
        raise AssertionError('External connection, publication, or LLM action')

    monkeypatch.setattr(socket.socket, 'connect', forbid)
    monkeypatch.setattr(socket.socket, 'connect_ex', forbid)
    monkeypatch.setattr(tts_job, 'get_storage_backend', forbid)
    monkeypatch.setattr(tts_job, 'notify_job_completed', forbid)
    monkeypatch.setattr(tts_job, 'notify_job_failed', forbid)
    monkeypatch.setattr(tts_job, 'get_narration_strategy', forbid)
    monkeypatch.setattr(runner, 'OUTPUT_DIR', tmp_path)
    monkeypatch.setattr(runner, 'STORAGE_BACKEND', 'local')
    monkeypatch.setattr(tts_api, 'OUTPUT_DIR', tmp_path)
    monkeypatch.setattr(tts_api, 'VOICE_SAMPLE_PATH', str(sample))
    monkeypatch.setattr(tts_api, 'PRIVATE_NARRATION_RESUME_ENABLED', True)
    monkeypatch.setattr(tts_api, 'STORAGE_BACKEND', 'local')
    monkeypatch.setattr('app.config.VOICE_SAMPLE_PATH', str(sample))
    monkeypatch.setattr('app.domains.voices.validate.validate_reference_wav', lambda _: [])
    monkeypatch.setattr('app.core.tts_engine.get_tts_engine', lambda: engine)
    engine = SimpleNamespace(
        is_ready=True,
        uncancel_job=Mock(),
        cancel_job=Mock(),
        reference_f0=None,
        voice_reference_sha256=checkpoints.sha256_file(sample),
    )
    monkeypatch.setattr(tts_job, 'get_studio_segment_words', lambda: 5)
    monkeypatch.setattr(
        'app.utils.text.split_into_large_segments', lambda text, size: text.split('\n\n')
    )
    monkeypatch.setattr(tts_job, 'get_effective_config', AsyncMock(return_value=({}, {})))
    monkeypatch.setattr('app.domains.enhancement.enhance_audio', lambda *_: None)
    monkeypatch.setattr(tts_job, 'validate_audio_quality', lambda _: {'true_peak_dbfs': -6.0})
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
        return paths

    monkeypatch.setattr(tts_job, 'synthesize_best_of_n_async', synthesize)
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
                engine=engine,
                run_dir=checkpoints.CheckpointRun(
                    tmp_path, JOB, ARTICLE, SCRIPT, 'founder-reality'
                ).directory,
                texts=[clean_text_for_tts(segment) for segment in SEGMENTS],
            )
    finally:
        for lock in checkpoints._uncertain_locks:
            lock.close()
        checkpoints._uncertain_locks.clear()
        assert not unexpected_calls


@pytest.mark.asyncio
async def test_restart_reuses_two_verified_clips_and_generates_only_one(fixture):
    async def interrupt():
        raise WorkerInterrupted

    fixture.behavior[fixture.texts[2]] = interrupt
    with pytest.raises(WorkerInterrupted):
        await fixture.run()
    assert await reap_orphaned_jobs(fixture.store) == {'held_private': 1}
    interrupted = await fixture.store.get(JOB)
    assert interrupted['status'] == 'blocked'
    assert interrupted['verified_clips'] == 2
    assert interrupted['safe_to_resume'] is False
    fixture.behavior.clear()
    fixture.calls.clear()
    first, second = BackgroundTasks(), BackgroundTasks()
    for tasks in (first, second):
        assert (await tts_api.resume_job(tasks, JOB)).status == 'queued'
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
    mp3.write_bytes(b'changed after completion')
    assert (await tts_api.get_status(JOB)).status == 'blocked'
    with pytest.raises(HTTPException) as exc:
        await tts_api.download(JOB)
    assert exc.value.status_code == 409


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
                run_dir.reconcile()
        finally:
            worker.kill()
            worker.wait(timeout=5)
    assert run_dir.reconcile() == 1
