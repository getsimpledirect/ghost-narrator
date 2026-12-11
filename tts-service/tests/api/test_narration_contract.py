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

"""Narrator API integration with synthetic voices and mocked model inference."""

import asyncio
import hashlib
import io
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import soundfile as sf

from app import config, main
from app.api import dependencies
from app.api.routes import tts, voices
from app.core import tts_engine
from app.domains import enhancement
from app.domains.job import store, tts_job
from app.domains.storage.local import LocalStorageBackend
from app.domains.synthesis import quality_check, scorer, service
from app.domains.voices.provenance import read_reference_provenance
from app.domains.voices.registry import get_voice_registry

SCRIPT = '## Qwen3-TTS\n\nDr. Ada Ng earned US$1,024.50 on 2031-04-07. H2O powers the S3 API.'
AUTH = {'Authorization': 'Bearer synthetic-test-key'}


def wav_bytes(hz):
    stream = io.BytesIO()
    t = np.arange(16_000 * 6) / 16_000
    envelope = np.where(t < 0.5, 0.0001, 0.1)
    sf.write(stream, envelope * np.sin(2 * np.pi * hz * t), 16_000, format='WAV')
    return stream.getvalue()


def pitch(path):
    samples, sr = sf.read(path)
    return round(int(np.abs(np.fft.rfft(samples)).argmax()) * sr / len(samples))


class SyntheticModel:
    def __init__(self):
        self.prompts = []
        self.calls = []

    def create_voice_clone_prompt(self, path, *, ref_text, x_vector_only_mode):
        reference_hz = pitch(path)
        self.prompts.append((reference_hz, ref_text, x_vector_only_mode))
        return reference_hz

    def generate_voice_clone(self, *, text, voice_clone_prompt, **kwargs):
        self.calls.append((text, voice_clone_prompt))
        timeline = np.arange(max(6400, 6400 * len(text.split()))) / 16_000
        audio = 0.12 * np.sin(2 * np.pi * voice_clone_prompt * timeline)
        return [audio], 16_000


def encode_mp3(input_path, output_path):
    subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', input_path, output_path],
        check=True,
        timeout=15,
    )
    return True


@pytest.fixture
async def narrator(tmp_path, monkeypatch):
    output = tmp_path / 'output'
    output.mkdir()
    job_store = store.JobStore()
    model = SyntheticModel()
    monkeypatch.setattr(tts_engine, '_engine', None)
    engine = tts_engine.get_tts_engine()
    engine._model = model
    engine._ready = True
    monkeypatch.setattr(tts_job, '_gpu_semaphore', None)
    monkeypatch.setattr(config, 'VOICE_SAMPLE_PATH', str(tmp_path / 'voices/default/reference.wav'))
    monkeypatch.setattr(config, 'VOICE_SAMPLE_REF_TEXT', 'Default calibration fixture only')
    monkeypatch.setattr(dependencies, 'TTS_API_KEY', 'synthetic-test-key')
    monkeypatch.setattr(tts_job, 'OUTPUT_DIR', output)
    monkeypatch.setattr(tts, 'OUTPUT_DIR', output)
    monkeypatch.setattr(tts, 'get_job_store', lambda: job_store)
    monkeypatch.setattr(store, 'get_job_store', lambda: job_store)
    monkeypatch.setattr(tts, 'N8N_CALLBACK_URL', '')
    monkeypatch.setattr(tts_job, 'get_job_store', lambda: job_store)
    backend = LocalStorageBackend(output_dir=str(output))
    monkeypatch.setattr(tts_job, 'get_storage_backend', lambda: backend)
    monkeypatch.setattr(
        tts_job, 'get_effective_config', AsyncMock(return_value=({'top_k': 25}, {}))
    )
    monkeypatch.setattr(tts_job, 'notify_job_completed', AsyncMock())
    monkeypatch.setattr(tts_job, 'notify_job_failed', AsyncMock())
    monkeypatch.setattr(enhancement, 'enhance_audio', lambda *_: None)
    monkeypatch.setattr(tts_job, 'apply_final_mastering', encode_mp3)
    monkeypatch.setattr(
        tts_job,
        'validate_audio_quality',
        lambda _: {
            'integrated_lufs': float(tts_job.TARGET_LUFS),
            'true_peak_dbfs': -2.0,
            'long_silence_gaps_count': 0,
        },
    )
    monkeypatch.setattr(quality_check, '_estimate_median_f0', pitch)
    monkeypatch.setattr(quality_check, '_chunk_passes_acoustic_gate', lambda *_: (True, ''))
    monkeypatch.setattr(quality_check, '_transcribe_wav', lambda _: SCRIPT)
    monkeypatch.setattr(scorer, '_transcribe_wav', lambda path: quality_check._transcribe_wav(path))
    monkeypatch.setattr(quality_check, '_detect_mid_phrase_drops', lambda *_: [])
    monkeypatch.setattr(tts_job, 'ENGINE_CONFIG', SimpleNamespace(best_of_n=2))

    def forbidden_rewrite():
        raise AssertionError('Exact jobs must bypass the rewrite service')

    monkeypatch.setattr(tts_job, 'get_narration_strategy', forbidden_rewrite)
    service.initialize_executor(2)
    try:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url='http://test', headers=AUTH
        ) as client:
            yield SimpleNamespace(
                http=client, store=job_store, model=model, engine=engine, output=output
            )
    finally:
        service.shutdown_executor()


async def upload(client, name, hz, overwrite=True):
    return await client.post(
        '/voices/upload',
        params={'name': name, 'overwrite': str(overwrite).lower()},
        files={'file': ('synthetic.wav', wav_bytes(hz), 'audio/wav')},
    )


async def submit(client, job_id, **changes):
    return await client.post(
        '/tts/generate',
        json={
            'job_id': job_id,
            'text': SCRIPT,
            'voice_profile': 'alpha',
            **changes,
        },
    )


async def status(client, job_id):
    response = await client.get(f'/tts/status/{job_id}')
    assert response.status_code == 200, response.text
    return response.json()


async def test_named_only_exact_verified_download_and_idempotency(narrator, monkeypatch):
    client = narrator.http
    assert (await client.get('/health/ready')).json() == {'ready': True, 'voice_available': False}
    alpha = (await upload(client, 'alpha', 143)).json()['voice_reference_id']
    beta = (await upload(client, 'beta', 217)).json()['voice_reference_id']
    assert alpha != beta
    assert set((await client.get('/voices')).json()['profiles']) >= {'alpha', 'beta'}
    assert (await client.get('/health/ready')).json()['voice_available'] is True
    assert not Path(config.VOICE_SAMPLE_PATH).exists()

    with monkeypatch.context() as m:
        from unittest.mock import Mock

        rewrite = Mock(side_effect=AssertionError('Rewrite must not be called'))
        m.setattr(tts_job, 'get_narration_strategy', rewrite)
        first, replay = await asyncio.gather(
            submit(client, 'alpha-job'), submit(client, 'alpha-job')
        )
        rewrite.assert_not_called()
    assert first.status_code == replay.status_code == 202
    assert (await submit(client, 'alpha-job', text='Different script')).json()['detail'][
        'code'
    ] == 'JOB_ID_CONFLICT'
    assert (await submit(client, 'alpha-job', voice_profile='beta')).status_code == 409
    assert (await submit(client, 'beta-job', voice_profile='beta')).status_code == 202

    job = await status(client, 'alpha-job')
    assert job['status'] == 'completed', job
    assert job['narration_mode'] == 'source_preserved'
    assert job['voice_reference_id'] == alpha and job['voice_profile'] == 'alpha'
    assert (await status(client, 'beta-job'))['voice_reference_id'] == beta
    assert job['input_sha256'] == hashlib.sha256(SCRIPT.encode()).hexdigest()
    assert job['model'] and job['generation_config']['top_k'] == 25
    assert job['audio_duration_seconds'] > 0 and job['processing_seconds'] >= 0
    assert job['verification']['mode'] == 'verified'
    assert job['verification']['status'] == 'passed'
    assert job['verification']['word_error_rate'] == 0
    assert job['verification']['checked_segments'] == 1
    assert narrator.model.calls == [(SCRIPT, 143), (SCRIPT, 217)]
    assert narrator.model.prompts == [(143, '', True), (217, '', True)]
    assert 'text' not in job and 'local_path' not in job
    jobs = (await client.get('/tts/jobs')).json()['jobs']
    assert 'reference_transcript' not in jobs['alpha-job']
    assert 'local_path' not in jobs['alpha-job']

    artifact = job['artifact']
    response = await client.get(artifact['download_url'])
    assert response.status_code == 200
    assert response.headers['content-type'] == 'audio/mpeg'
    assert len(response.content) == artifact['size_bytes']
    assert hashlib.sha256(response.content).hexdigest() == artifact['sha256']
    # A same-length replacement must fail the digest check, too.
    Path((await narrator.store.get('alpha-job'))['local_path']).write_bytes(
        b'X' * artifact['size_bytes']
    )
    bad = await client.get(artifact['download_url'])
    assert bad.status_code == 410 and bad.json()['detail']['code'] == 'ARTIFACT_INTEGRITY_FAILED'


async def test_voice_profile_errors_and_atomic_replacement(narrator):
    client = narrator.http
    assert (await submit(client, 'unknown')).json()['detail']['code'] == 'VOICE_PROFILE_NOT_FOUND'
    assert (await submit(client, 'unknown-default', voice_profile='default')).status_code == 503
    assert (await submit(client, 'bad-name', voice_profile='../outside')).json()['detail'][
        'code'
    ] == 'VOICE_PROFILE_INVALID'
    dest = get_voice_registry().profile_path('broken')
    dest.write_bytes(b'invalid wav')
    bad = await submit(client, 'bad', voice_profile='broken')
    assert bad.status_code == 400 and bad.json()['detail']['code'] == 'VOICE_REFERENCE_INVALID'
    bad_upload = await client.post(
        '/voices/upload?name=broken', files={'file': ('bad.wav', b'invalid')}
    )
    assert bad_upload.status_code == 422

    first = await upload(client, 'alpha', 143, overwrite=False)
    assert first.status_code == 201
    duplicate = await upload(client, 'alpha', 217, overwrite=False)
    assert (
        duplicate.status_code == 409
        and duplicate.json()['detail']['code'] == 'VOICE_PROFILE_EXISTS'
    )
    await submit(client, 'before')
    await submit(client, 'reuse')
    assert narrator.model.prompts == [(143, '', True)]
    changed = await upload(client, 'alpha', 217)
    await submit(client, 'after')
    assert (await status(client, 'after'))['voice_reference_id'] == changed.json()[
        'voice_reference_id'
    ]
    assert narrator.model.prompts[-1] == (217, '', True)
    assert (await client.delete('/voices/alpha')).status_code == 200
    assert (await submit(client, 'before')).json()['status'] == 'completed'
    await upload(client, 'alpha', 217)
    await submit(client, 'after-recreate')
    assert narrator.model.prompts == [(143, '', True), (217, '', True), (217, '', True)]


async def test_queue_recovery_retains_pinned_voice_and_rejects_a_replacement(narrator, monkeypatch):
    client = narrator.http
    alpha = (await upload(client, 'alpha', 143)).json()['voice_reference_id']
    beta = (await upload(client, 'beta', 217)).json()['voice_reference_id']
    monkeypatch.setattr(tts, 'run_tts_job', AsyncMock())
    await submit(client, 'recovered-alpha')
    await submit(client, 'recovered-beta', voice_profile='beta')
    await upload(client, 'beta', 249)
    assert await store.reap_orphaned_jobs(narrator.store) == {'resumed': 2}
    resumed = [
        task for task in asyncio.all_tasks() if task.get_name().startswith('resume-recovered-')
    ]
    assert len(resumed) == 2
    await asyncio.gather(*resumed)
    valid = await status(client, 'recovered-alpha')
    invalid = await status(client, 'recovered-beta')
    assert valid['status'] == 'completed' and valid['voice_reference_id'] == alpha
    assert invalid['status'] == 'failed' and invalid['voice_reference_id'] == beta
    assert invalid['error_code'] == 'VOICE_REFERENCE_CHANGED'
    assert invalid['artifact'] is None
    assert narrator.model.calls == [(SCRIPT, 143)]


async def test_legacy_ghost_rewrite_and_default_transcript(narrator, monkeypatch):
    path = Path(config.VOICE_SAMPLE_PATH)
    path.parent.mkdir(parents=True)
    path.write_bytes(wav_bytes(181))
    seen = []

    async def rewrite(text):
        seen.append(text)
        yield 'This came from the Ghost rewrite service.'

    monkeypatch.setattr(
        tts_job, 'get_narration_strategy', lambda: SimpleNamespace(narrate_iter=rewrite)
    )
    body = {
        'text': SCRIPT,
        'job_id': 'backfill-blog-example-pid-123-article-1900000000000',
        'site_slug': 'blog-example',
    }
    response = await narrator.http.post('/tts/generate', json=body)
    assert response.status_code == 202
    job = await status(narrator.http, body['job_id'])
    assert job['status'] == 'completed'
    assert job['verification']['status'] == 'skipped'
    assert job['narration_mode'] == 'rewrite'
    assert seen == [SCRIPT]
    assert narrator.model.prompts == [(181, 'Default calibration fixture only', False)]
    await upload(narrator.http, 'alpha', 143)
    result = await submit(
        narrator.http,
        'explicit-rewrite',
        preserve_source_wording=False,
        verification_mode='unverified',
    )
    assert result.status_code == 202
    assert (await status(narrator.http, 'explicit-rewrite'))['narration_mode'] == 'rewrite'
    assert seen == [SCRIPT, SCRIPT]


async def test_legacy_static_workflow_keeps_default_and_honors_exact_override(
    narrator, monkeypatch
):
    # This is the payload already-imported static n8n workflows send.
    path = Path(config.VOICE_SAMPLE_PATH)
    path.parent.mkdir(parents=True)
    path.write_bytes(wav_bytes(181))
    monkeypatch.setattr(tts, 'N8N_CALLBACK_URL', 'http://n8n.test/webhook/tts-callback')

    rewritten = 'This came from the legacy rewrite service.'
    seen = []

    async def rewrite(text):
        seen.append(text)
        yield rewritten

    monkeypatch.setattr(
        tts_job, 'get_narration_strategy', lambda: SimpleNamespace(narrate_iter=rewrite)
    )
    monkeypatch.setattr(quality_check, '_transcribe_wav', lambda _: rewritten)
    body = {
        'text': SCRIPT,
        'job_id': 'my-book-chapter-1',
        'storage_path': 'books/chapter-1.mp3',
    }
    response = await narrator.http.post('/tts/generate', json=body)
    assert response.status_code == 202
    legacy = await status(narrator.http, body['job_id'])
    assert legacy['narration_mode'] == 'rewrite'
    assert legacy['status'] == 'completed'
    assert legacy['verification']['mode'] == 'unverified'
    assert legacy['verification']['status'] == 'skipped'
    assert seen == [SCRIPT]

    monkeypatch.setattr(quality_check, '_transcribe_wav', lambda _: SCRIPT)
    exact_id = 'my-book-chapter-2'
    response = await narrator.http.post(
        '/tts/generate',
        json={
            **body,
            'job_id': exact_id,
            'storage_path': 'books/chapter-2.mp3',
            'preserve_source_wording': True,
            'verification_mode': 'verified',
        },
    )
    assert response.status_code == 202
    exact = await status(narrator.http, exact_id)
    assert exact['narration_mode'] == 'source_preserved'
    assert exact['status'] == 'completed'
    assert exact['verification']['status'] == 'passed'
    assert narrator.model.calls[-1] == (SCRIPT, 181)
    assert seen == [SCRIPT]


async def test_long_exact_text_and_best_of_n_keeps_wording_order(narrator, monkeypatch):
    await upload(narrator.http, 'alpha', 143)
    text = '\n\n'.join(
        f'{SCRIPT}\nHeading {n} with NASA, €23.50, and a C++ example.' for n in range(4)
    )
    monkeypatch.setattr(tts_job, 'get_studio_segment_words', lambda: 28)
    monkeypatch.setattr(quality_check, '_transcribe_wav', lambda _: None)
    result = await submit(narrator.http, 'long', text=text, verification_mode='unverified')
    assert result.status_code == 202
    job = await status(narrator.http, 'long')
    assert job['status'] == 'completed' and job['verification']['status'] == 'skipped'
    assert job['verification']['word_error_rate'] is None
    assert job['progress']['segments_total'] > 1
    segments = [
        text
        for i, (text, _) in enumerate(narrator.model.calls)
        if i == 0 or text != narrator.model.calls[i - 1][0]
    ]
    assert ' '.join(' '.join(segments).split()) == ' '.join(text.split())
    assert {ref for _, ref in narrator.model.calls} == {143}


async def test_seed_sweep_and_split_use_pinned_voice_and_record_final_wer(narrator, monkeypatch):
    await upload(narrator.http, 'alpha', 143)
    await upload(narrator.http, 'beta', 217)
    checked = []

    def reject_twice(path, words, ref_f0):
        checked.append(ref_f0)
        return len(checked) >= 3, 'forced recovery fixture'

    monkeypatch.setattr(quality_check, '_chunk_passes_acoustic_gate', reject_twice)
    await submit(narrator.http, 'split-recovery', voice_profile='beta')
    job = await status(narrator.http, 'split-recovery')
    assert job['status'] == 'completed', job
    assert len(checked) >= 3 and set(checked) == {217}
    assert job['verification']['status'] == 'passed'
    assert job['verification']['regenerated_segments'] == [0]
    assert job['verification']['word_error_rate'] == 0
    assert len({text for text, _ in narrator.model.calls}) >= 3  # Full segment plus split halves.
    assert {ref for _, ref in narrator.model.calls} == {217}


@pytest.mark.parametrize(
    'transcript, outcome', [(None, 'unavailable'), ('different words', 'failed')]
)
async def test_verified_transcript_failure_is_terminal(narrator, monkeypatch, transcript, outcome):
    await upload(narrator.http, 'alpha', 143)
    monkeypatch.setattr(quality_check, '_transcribe_wav', lambda _: transcript)
    await submit(narrator.http, 'missing-transcript')
    job = await status(narrator.http, 'missing-transcript')
    assert job['status'] == 'failed'
    assert job['verification']['status'] == outcome
    assert job['verification']['failed_segments'] == [0]
    assert job['artifact'] is None
    assert (await narrator.http.get('/tts/download/missing-transcript')).status_code == 409


@pytest.mark.parametrize('output', [None, b'', b'not mp3'])
async def test_no_completion_for_missing_empty_or_invalid_mp3(narrator, monkeypatch, output):
    await upload(narrator.http, 'alpha', 143)

    def fake_mastering(_, path):
        if output is not None:
            Path(path).write_bytes(output)
        return True

    monkeypatch.setattr(tts_job, 'apply_final_mastering', fake_mastering)
    await submit(narrator.http, 'invalid-artifact')
    job = await status(narrator.http, 'invalid-artifact')
    assert job['status'] == 'failed'
    assert job['error_code'] == 'ARTIFACT_INVALID'
    assert job['artifact'] is None
    assert not (narrator.output / 'invalid-artifact.mp3').exists()


async def test_cancelled_jobs_remain_terminal_and_redact_private_inputs(narrator, monkeypatch):
    client = narrator.http
    await upload(client, 'alpha', 143)
    real_run = tts.run_tts_job
    monkeypatch.setattr(tts, 'run_tts_job', AsyncMock())
    await submit(client, 'cancel-me')
    assert (await client.post('/tts/pause/cancel-me')).json()['status'] == 'paused'
    assert (await client.post('/tts/resume/cancel-me')).json()['status'] == 'queued'
    assert (await client.delete('/tts/cancel-me')).json() == {
        'job_id': 'cancel-me',
        'status': 'cancelled',
    }
    record = await narrator.store.get('cancel-me')
    await real_run('cancel-me', SCRIPT, record['gcs_object_path'], preserve_source_wording=True)
    assert (await submit(client, 'cancel-me')).json()['status'] == 'cancelled'
    assert (await status(client, 'cancel-me'))['verification']['status'] == 'skipped'
    assert not narrator.model.calls
    bad = await submit(client, 'bad job', text=SCRIPT)
    assert bad.status_code == 422 and SCRIPT not in bad.text
    assert (
        await client.get('/tts/status/cancel-me', headers={'Authorization': 'Bearer wrong'})
    ).json()['detail']['code'] == 'AUTH_INVALID'
    spec = (await client.get('/openapi.json')).json()
    assert set(spec['components']['schemas']['VerificationEvidence']['properties']) >= {
        'word_error_rate',
        'regenerated_segments',
        'failed_segments',
    }
    assert any(
        p['name'] == 'overwrite' for p in spec['paths']['/voices/upload']['post']['parameters']
    )


async def test_server_restarts_with_completed_download_and_cleans_staging(narrator, monkeypatch):
    await upload(narrator.http, 'alpha', 143)
    await submit(narrator.http, 'persistent')
    job = await status(narrator.http, 'persistent')
    assert job['status'] == 'completed'
    staged = narrator.output / '.work' / 'interrupted'
    staged.mkdir()
    (staged / 'reference.wav').write_bytes(wav_bytes(143))
    (narrator.output / 'operator-evidence.txt').write_text('untouched fixture')

    from app.domains.tts_config import store as generation_store

    monkeypatch.setattr(main, 'OUTPUT_DIR', narrator.output)
    monkeypatch.setattr(main, 'validate_config', lambda: None)
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main, 'get_job_store', lambda: narrator.store)
    monkeypatch.setattr(main, 'initialize_job_store', AsyncMock())
    monkeypatch.setattr(main, '_background_model_loader', AsyncMock())
    monkeypatch.setattr(main, 'get_cache', lambda: SimpleNamespace(is_available=False))
    monkeypatch.setattr(main, 'initialize_http_client', lambda: None)
    monkeypatch.setattr(main, 'close_http_client', AsyncMock())
    monkeypatch.setattr(main, 'GCS_BUCKET_NAME', '')
    monkeypatch.setattr(generation_store, 'initialize', AsyncMock())

    async with main.lifespan(main.app):
        assert not staged.exists()
        assert (narrator.output / 'operator-evidence.txt').is_file()
        response = await narrator.http.get(job['artifact']['download_url'])
        assert hashlib.sha256(response.content).hexdigest() == job['artifact']['sha256']


async def test_verified_final_acoustic_evidence_must_be_available(narrator, monkeypatch):
    await upload(narrator.http, 'alpha', 143)
    monkeypatch.setattr(tts_job, 'validate_audio_quality', lambda _: {'true_peak_dbfs': -2.0})
    await submit(narrator.http, 'no-acoustic-evidence')
    job = await status(narrator.http, 'no-acoustic-evidence')
    assert job['status'] == 'failed' and job['error_code'] == 'VERIFICATION_UNAVAILABLE'
    assert job['verification']['word_error_rate'] == 0
    assert job['verification']['acoustic_metrics'] == {'true_peak_dbfs': -2.0}
    assert job['artifact'] is None


async def test_retry_recovers_when_redis_acknowledgement_is_lost(narrator, monkeypatch):
    from app.core.exceptions import JobStoreError

    await upload(narrator.http, 'alpha', 143)
    create = narrator.store.create_if_not_exists

    async def lost_reply(job_id, payload):
        assert await create(job_id, payload)
        raise JobStoreError('Synthetic lost reply')

    with monkeypatch.context() as m:
        m.setattr(narrator.store, 'create_if_not_exists', lost_reply)
        response = await submit(narrator.http, 'lost-reply')
        assert response.status_code == 503
        assert response.json()['detail']['code'] == 'JOB_STORE_UNAVAILABLE'
    assert not narrator.model.calls
    assert (await submit(narrator.http, 'lost-reply')).status_code == 202
    assert (await status(narrator.http, 'lost-reply'))['status'] == 'completed'
    assert narrator.model.calls == [(SCRIPT, 143)]
    blocked = await narrator.http.delete('/tts/lost-reply?cancel_only=true')
    assert blocked.status_code == 409
    assert (await status(narrator.http, 'lost-reply'))['status'] == 'completed'


async def test_loudness_regeneration_keeps_reference_and_rechecks_wer(narrator, monkeypatch):
    await upload(narrator.http, 'alpha', 143)
    await upload(narrator.http, 'beta', 217)
    segments = [' '.join([word] * 45) + '.' for word in ('alpha', 'beta', 'gamma')]
    transcriptions = []

    def index_for(path):
        return int(Path(path).stem.split('_')[1])

    def transcript(path):
        index = index_for(path)
        transcriptions.append(index)
        return segments[index]

    monkeypatch.setattr(tts_job, 'get_studio_segment_words', lambda: 45)
    synthesize = narrator.model.generate_voice_clone

    def synthesize_one_quiet_take(*, text, **kwargs):
        first_quiet_take = text == segments[1] and not any(
            script == text for script, _ in narrator.model.calls
        )
        (audio,), sample_rate = synthesize(text=text, **kwargs)
        return [audio / 8 if first_quiet_take else audio], sample_rate

    monkeypatch.setattr(narrator.model, 'generate_voice_clone', synthesize_one_quiet_take)
    monkeypatch.setattr(quality_check, '_transcribe_wav', transcript)
    await submit(
        narrator.http, 'loudness-recovery', text='\n\n'.join(segments), voice_profile='beta'
    )
    job = await status(narrator.http, 'loudness-recovery')
    assert job['status'] == 'completed', job
    assert job['verification']['checked_segments'] == 3
    assert job['verification']['regenerated_segments'] == [1]
    assert job['verification']['word_error_rate'] == 0
    assert transcriptions.count(1) > transcriptions.count(0)
    assert {prompt for _, prompt in narrator.model.calls} == {217}


@pytest.mark.parametrize('byte_range', [None, 'bytes=3-10'])
async def test_download_serves_the_verified_file_after_replacement(narrator, byte_range):
    await upload(narrator.http, 'alpha', 143)
    await submit(narrator.http, 'verified-handle')
    stored = await narrator.store.get('verified-handle')
    artifact_path = Path(stored['local_path'])
    verified_bytes = artifact_path.read_bytes()
    substitute = artifact_path.with_suffix('.substitute')
    substitute.write_bytes(b'x' * len(verified_bytes))

    async def replace_after_response_start(scope, receive, send):
        async def send_and_replace(message):
            if message['type'] == 'http.response.start':
                substitute.replace(artifact_path)
            await send(message)

        await main.app(scope, receive, send_and_replace)

    transport = httpx.ASGITransport(app=replace_after_response_start)
    async with httpx.AsyncClient(
        transport=transport, base_url='http://test', headers=AUTH
    ) as client:
        headers = {'Range': byte_range} if byte_range else {}
        response = await client.get('/tts/download/verified-handle', headers=headers)

    assert response.headers['etag'] == '"' + stored['artifact']['sha256'] + '"'
    assert response.status_code == (206 if byte_range else 200)
    assert response.content == (verified_bytes[3:11] if byte_range else verified_bytes)


async def test_terminal_cleanup_is_exclusive_and_cannot_delete_a_reused_id(narrator, monkeypatch):
    client = narrator.http
    await upload(client, 'alpha', 143)
    await submit(client, 'reuse-after-delete')
    original = await narrator.store.get('reuse-after-delete')
    original_path = Path(original['local_path'])
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    run_in_threadpool = tts.run_in_threadpool
    cleanup_calls = []

    async def hold_old_cleanup(function, *args, **kwargs):
        if function is tts._remove_local_download:
            cleanup_calls.append(args)
            if len(cleanup_calls) == 1:
                cleanup_started.set()
                await finish_cleanup.wait()
        return await run_in_threadpool(function, *args, **kwargs)

    monkeypatch.setattr(tts, 'run_in_threadpool', hold_old_cleanup)
    first = asyncio.create_task(client.delete('/tts/reuse-after-delete'))
    try:
        await asyncio.wait_for(cleanup_started.wait(), 5)
        duplicate = await client.delete('/tts/reuse-after-delete')
        assert duplicate.status_code == 409
        assert duplicate.json()['detail']['code'] == 'JOB_STATE_CONFLICT'
        # Represent expiry/eviction while old filesystem cleanup is suspended.
        assert await narrator.store.delete('reuse-after-delete')
        await submit(client, 'reuse-after-delete')
        replacement = await narrator.store.get('reuse-after-delete')
        assert replacement['status'] == 'completed'
        replacement_path = Path(replacement['local_path'])
        assert replacement_path != original_path
    finally:
        finish_cleanup.set()
        old_response = await asyncio.wait_for(first, 5)

    assert old_response.status_code == 409
    assert len(cleanup_calls) == 1
    assert not original_path.exists()
    assert replacement_path.is_file()
    assert (await narrator.store.get('reuse-after-delete'))['created_at'] == replacement[
        'created_at'
    ]
    response = await client.get('/tts/download/reuse-after-delete')
    assert response.status_code == 200
    assert hashlib.sha256(response.content).hexdigest() == replacement['artifact']['sha256']


async def test_local_exports_cannot_overwrite_verified_downloads(narrator):
    client = narrator.http
    await upload(client, 'alpha', 143)
    await upload(client, 'beta', 217)
    await submit(client, 'protected-audio')
    original = await narrator.store.get('protected-audio')
    assert Path(original['local_path']).parent.name == '.artifacts'

    await submit(client, 'other-audio', voice_profile='beta', storage_path='protected-audio.mp3')
    assert (await status(client, 'other-audio'))['status'] == 'completed'
    assert (narrator.output / 'protected-audio.mp3').is_file()
    response = await client.get('/tts/download/protected-audio')
    assert hashlib.sha256(response.content).hexdigest() == original['artifact']['sha256']

    reserved = await submit(client, 'reserved-location', storage_path='.artifacts/reserved.mp3')
    assert reserved.status_code == 400
    assert reserved.json()['detail']['code'] == 'STORAGE_PATH_INVALID'


async def test_legacy_flat_download_and_terminal_delete(narrator):
    await upload(narrator.http, 'alpha', 143)
    await upload(narrator.http, 'beta', 217)
    await submit(narrator.http, 'modern-source')
    source = await narrator.store.get('modern-source')
    audio = Path(source['local_path']).read_bytes()
    legacy_path = narrator.output / 'legacy-flat.mp3'
    legacy_path.write_bytes(audio)
    await narrator.store.set('legacy-flat', {'status': 'completed', 'local_path': str(legacy_path)})

    async def attempt_export_after_response_start(scope, receive, send):
        async def send_after_export_attempt(message):
            if message['type'] == 'http.response.start':
                submission = await submit(
                    narrator.http,
                    'legacy-collision',
                    voice_profile='beta',
                    storage_path=legacy_path.name,
                )
                assert submission.status_code == 202
                collision = await status(narrator.http, 'legacy-collision')
                assert collision['status'] == 'failed', collision
                assert collision['error_code'] == 'STORAGE_UPLOAD_FAILED'
            await send(message)

        await main.app(scope, receive, send_after_export_attempt)

    transport = httpx.ASGITransport(app=attempt_export_after_response_start)
    async with httpx.AsyncClient(
        transport=transport, base_url='http://test', headers=AUTH
    ) as client:
        response = await client.get('/tts/download/legacy-flat', headers={'Range': 'bytes=2-7'})
    assert response.status_code == 206
    assert response.content == audio[2:8]
    assert legacy_path.read_bytes() == audio
    cancelled = await narrator.http.delete('/tts/legacy-flat?cancel_only=true')
    assert cancelled.status_code == 409
    assert legacy_path.is_file()
    deleted = await narrator.http.delete('/tts/legacy-flat')
    assert deleted.status_code == 200
    assert deleted.json()['status'] == 'deleted'
    assert not legacy_path.exists()
    assert await narrator.store.get('legacy-flat') is None


@pytest.mark.parametrize('source_format', ['wav', 'mp3', 'm4a'])
async def test_authorized_reference_upload_normalizes_and_preserves_private_provenance(
    narrator, tmp_path, source_format
):
    hz = 179
    source_path = tmp_path / 'synthetic.wav'
    # Retain a low-amplitude region after lossy encoding so the existing
    # reference-noise gate can measure it.
    t = np.arange(16000 * 6) / 16000
    amplitude = np.where(t < 1.2, 0.0008, 0.12)
    sf.write(source_path, amplitude * np.sin(2 * np.pi * hz * t), 16000)
    recording = source_path
    if source_format != 'wav':
        recording = tmp_path / f'synthetic.{source_format}'
        subprocess.run(
            [
                'ffmpeg',
                '-nostdin',
                '-v',
                'error',
                '-i',
                str(source_path),
                '-b:a',
                '128k',
                str(recording),
            ],
            check=True,
            timeout=15,
        )
    upload_bytes = recording.read_bytes()
    transcript = 'This is a private synthetic reference transcript.'
    client = narrator.http

    async def register(text):
        return await client.post(
            '/voices/upload',
            params={'name': 'synthetic-reference'},
            data={'consent': 'true', 'transcript': text},
            files={'file': (f'synthetic.{source_format}', upload_bytes)},
        )

    first = await register(transcript)
    assert first.status_code == 201, first.text
    reference_id = first.json()['voice_reference_id']
    assert transcript not in first.text
    registry = get_voice_registry()
    profile = registry.identify('synthetic-reference', validate=True)
    assert profile.reference_id == reference_id
    assert profile.transcript == transcript
    info = sf.info(profile.path)
    assert (info.format, info.subtype, info.samplerate, info.channels) == (
        'WAV',
        'PCM_16',
        24000,
        1,
    )
    assert (profile.path.stat().st_mode & 0o777) == 0o600
    assert [entry.name for entry in profile.path.parent.iterdir()] == [profile.path.name]
    with profile.path.open('rb') as audio:
        provenance = read_reference_provenance(audio)
    assert provenance.source_sha256 == hashlib.sha256(upload_bytes).hexdigest()
    assert provenance.source_format == source_format and provenance.consent_attested

    repeated = await register(transcript)
    assert repeated.json()['voice_reference_id'] == reference_id
    first_job = await submit(client, 'profile-v1', voice_profile='synthetic-reference')
    assert first_job.status_code == 202
    assert (await status(client, 'profile-v1'))['status'] == 'completed'
    assert narrator.model.prompts[-1] == (hz, transcript, False)

    revised = transcript + ' Revised.'
    replacement = await register(revised)
    assert replacement.status_code == 201
    assert replacement.json()['voice_reference_id'] != reference_id
    await submit(client, 'profile-v2', voice_profile='synthetic-reference')
    assert (await status(client, 'profile-v2'))['status'] == 'completed'
    assert narrator.model.prompts == [(hz, transcript, False), (hz, revised, False)]
    assert transcript not in (await client.get('/voices')).text
    assert transcript not in (await client.get('/tts/status/profile-v1')).text
    assert (await client.delete('/voices/synthetic-reference')).status_code == 200
    assert not profile.path.exists()


@pytest.mark.parametrize(
    ('file_name', 'data'),
    [
        ('synthetic.mp3', {}),
        ('synthetic.m4a', {}),
        ('synthetic.wav', {'transcript': 'Private reference transcript.'}),
        ('synthetic.wav', {'consent': 'false'}),
    ],
)
async def test_extended_upload_or_explicit_denial_requires_consent(narrator, file_name, data):
    response = await narrator.http.post(
        '/voices/upload?name=unauthorized-fixture',
        data=data,
        files={'file': (file_name, wav_bytes(143))},
    )
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'VOICE_CONSENT_REQUIRED'
    assert 'unauthorized-fixture' not in get_voice_registry().list_profiles()


async def test_chunked_voice_upload_is_bounded_and_auth_precedes_parsing(narrator, monkeypatch):
    monkeypatch.setattr(voices, '_MAX_MULTIPART_BYTES', 1024)

    async def chunks():
        yield b'--sample\r\nContent-Disposition: form-data; name="file"; filename="fake.wav"\r\n\r\n'
        yield b'x' * 900
        yield b'x' * 200
        pytest.fail('The request stream was consumed after crossing the bound')

    response = await narrator.http.post(
        '/voices/upload?name=oversized',
        headers={'Content-Type': 'multipart/form-data; boundary=sample'},
        content=chunks(),
    )
    assert response.status_code == 413
    assert response.json()['detail']['code'] == 'VOICE_UPLOAD_TOO_LARGE'

    async def unauthorized_chunks():
        pytest.fail('An unauthenticated request reached multipart parsing')
        yield b''

    response = await narrator.http.post(
        '/voices/upload?name=oversized',
        headers={
            'Content-Type': 'multipart/form-data; boundary=sample',
            'Authorization': 'Bearer invalid-key',
        },
        content=unauthorized_chunks(),
    )
    assert response.status_code == 403
    assert 'oversized' not in get_voice_registry().list_profiles()


async def test_reject_wrong_container_and_document_public_upload_fields(narrator):
    client = narrator.http
    response = await client.post(
        '/voices/upload?name=wrong-container',
        data={'consent': 'true'},
        files={'file': ('wrong.m4a', wav_bytes(143))},
    )
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'VOICE_REFERENCE_INVALID'
    upload_schema = (await client.get('/openapi.json')).json()['paths']['/voices/upload']['post']
    properties = upload_schema['requestBody']['content']['multipart/form-data']['schema'][
        'properties'
    ]
    assert set(properties) == {'file', 'consent', 'transcript'}
    assert properties['file']['format'] == 'binary'


async def test_legacy_reference_stays_readable_and_rejected_replacement_leaves_it_intact(narrator):
    registry = get_voice_registry()
    destination = registry.profile_path('legacy-raw')
    raw = wav_bytes(143)
    destination.write_bytes(raw)
    before = registry.identify('legacy-raw', validate=True)
    assert before.transcript == ''
    assert before.reference_id == hashlib.sha256(hashlib.sha256(raw).digest()).hexdigest()

    silent = io.BytesIO()
    sf.write(silent, np.zeros(16000 * 6), 16000, format='WAV')
    response = await narrator.http.post(
        '/voices/upload?name=legacy-raw',
        files={'file': ('replacement.wav', silent.getvalue())},
    )
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'VOICE_REFERENCE_INVALID'
    assert registry.identify('legacy-raw', validate=True) == before
    assert destination.read_bytes() == raw
    assert list(destination.parent.iterdir()) == [destination]


async def test_same_byte_legacy_wav_reupload_keeps_pinned_identity(narrator):
    registry = get_voice_registry()
    path = registry.profile_path('existing-wav')
    original = wav_bytes(143)
    path.write_bytes(original)
    before = registry.identify('existing-wav', validate=True)
    inode = path.stat().st_ino

    response = await narrator.http.post(
        '/voices/upload?name=existing-wav',
        files={'file': ('same-reference.wav', original, 'audio/wav')},
    )

    assert response.status_code == 201, response.text
    assert response.json()['voice_reference_id'] == before.reference_id
    assert path.stat().st_ino == inode
    assert path.read_bytes() == original


@pytest.mark.parametrize(('seconds', 'status_code'), [(120, 201), (120.01, 422)])
async def test_m4a_duration_cap_distinguishes_padding_from_longer_input(
    narrator, tmp_path, seconds, status_code
):
    rate = 44100
    source_path = tmp_path / 'boundary.wav'
    compressed_path = tmp_path / 'boundary.m4a'
    t = np.arange(round(seconds * rate), dtype=np.float32) / rate
    amplitude = np.where(t < 12, 0.0008, 0.12)
    sf.write(source_path, amplitude * np.sin(2 * np.pi * 179 * t), rate)
    subprocess.run(
        [
            'ffmpeg',
            '-nostdin',
            '-v',
            'error',
            '-i',
            str(source_path),
            '-c:a',
            'aac',
            str(compressed_path),
        ],
        check=True,
        timeout=15,
    )

    response = await narrator.http.post(
        '/voices/upload?name=boundary',
        files={'file': ('boundary.m4a', compressed_path.read_bytes(), 'audio/mp4')},
        data={'consent': 'true'},
    )

    assert response.status_code == status_code, response.text
    if status_code == 201:
        reference = get_voice_registry().identify('boundary', validate=True)
        info = sf.info(reference.path)
        assert info.frames == info.samplerate * 120
    else:
        assert 'boundary' not in get_voice_registry().list_profiles()
