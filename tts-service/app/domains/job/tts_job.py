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
TTS job runner service for background processing.

Provides the main job execution pipeline that orchestrates
text chunking, synthesis, per-chunk normalization, audio
concatenation with dynamic gaps, final mastering, upload,
and notifications.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import shutil
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Optional

from pydub import AudioSegment as _AudioSegment

from app.config import (
    ARTIFACT_DIR_NAME,
    DEVICE,
    MAX_JOB_DURATION_SECONDS,
    MP3_BITRATE,
    OUTPUT_DIR,
    SELECTED_TTS_MODEL,
    TARGET_LUFS,
    TTS_LANGUAGE,
)
from app.core.exceptions import (
    ChunkExhaustedError,
    InvalidArtifactError,
    JobDeletedError,
    JobStoreError,
    NarrationError,
    StorageUploadError,
    VerificationUnavailableError,
)
from app.core.hardware import ENGINE_CONFIG, get_studio_segment_words
from app.domains.job.checkpoints import (
    MAX_PRIVATE_ATTEMPTS,
    CheckpointConflict,
    CheckpointRun,
    NarrationStopped,
    WorkerStateUnknown,
    sha256_file,
    sha256_text,
)
from app.domains.job.notification import notify_job_completed, notify_job_failed
from app.domains.job.state import TERMINAL_STATES
from app.domains.job.store import get_job_store
from app.domains.narration.factory import get_narration_strategy
from app.domains.storage import get_storage_backend
from app.domains.synthesis.concatenate import concatenate_audio_auto
from app.domains.synthesis.quality import apply_final_mastering, inspect_mp3, validate_audio_quality
from app.domains.synthesis.quality_check import (
    WER_THRESHOLD,
    SegmentVerification,
    _check_segment_consistency,
    _quality_check_and_resynthesize,
)
from app.domains.synthesis.service import (
    cleanup_chunk_files,
    get_executor,
    synthesize_best_of_n_async,
    synthesize_single_shot_async,
    synthesize_with_pauses,
)
from app.domains.tts_config.store import get_effective_config
from app.domains.voices.registry import get_voice_registry

logger = logging.getLogger(__name__)

# Process-wide GPU serialization semaphore — created lazily.
# asyncio.Semaphore requires no running event loop at construction time in
# Python 3.10+, and is always acquired from coroutines in a single event loop.
_gpu_semaphore: Optional[asyncio.Semaphore] = None


def get_gpu_semaphore() -> asyncio.Semaphore:
    """Return the process-wide GPU serialization semaphore (lazily created).

    Limits concurrent GPU-bound pipeline execution to one job at a time.
    Without this, concurrent jobs fight _synthesis_lock at the chunk level
    (~50% throughput each) and Ollama queues their LLM requests past
    LLM_TIMEOUT, triggering cascading retry storms.

    Non-GPU steps (quality validation, upload, cleanup, webhook) run outside
    the semaphore so the GPU slot is released as soon as the MP3 is ready.
    """
    global _gpu_semaphore
    if _gpu_semaphore is None:
        _gpu_semaphore = asyncio.Semaphore(1)
    return _gpu_semaphore


def _span(name: str):
    """Return an OTel span context manager, or a no-op if tracing is unavailable."""
    try:
        from app.core.tracing import tracer

        if tracer is not None:
            return tracer.start_as_current_span(name)
    except Exception:
        pass
    return nullcontext()


async def run_tts_job(
    job_id: str,
    text: str,
    gcs_object_path: str,
    site_slug: str = 'site',
    preserve_source_wording: bool = False,
    *,
    checkpoints: CheckpointRun | None = None,
) -> None:
    """
    Execute the complete TTS pipeline with parallel processing and optimizations.

    The pipeline is divided into two fully decoupled phases:
    1. Narration phase — LLM rewrites article text into a spoken script (no audio).
    2. Synthesis phase — Qwen3-TTS converts the script to audio (one path only).

    This decoupling eliminates the prior dual-path bug where chunked TTS ran
    during narration and was immediately discarded and re-synthesized via
    single-shot, causing up to 10× redundant GPU work and 7200s timeouts.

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
    start_time = time.time()
    processing_started = None
    loop = asyncio.get_running_loop()
    job_dir = None
    final_mp3 = None
    engine = None
    job_store = get_job_store()
    executor = get_executor()
    initial = await job_store.get(job_id, strict=True)
    if not initial or initial.get('status') in TERMINAL_STATES:
        return
    if bool(initial.get('article_sha256')) != bool(checkpoints):
        logger.warning('Job "%s" no longer matches its dispatch mode.', job_id)
        return

    created_at = initial.get('created_at')
    # The stored payload is authoritative if an earlier dispatch arrived
    # after expiry and the ID was already assigned to a new request.
    if initial.get('text') is not None:
        text = initial['text']
        gcs_object_path = initial['gcs_object_path']
        site_slug = initial.get('site_slug', 'site')
        preserve_source_wording = initial.get('preserve_source_wording', preserve_source_wording)

    private_attempt = checkpoints.attempt if checkpoints else None
    if checkpoints:
        if checkpoints.request != {
            'article': initial.get('article_sha256'),
            'script': sha256_text(text),
            'site': site_slug,
        }:
            raise CheckpointConflict('Worker job record differs from the claimed request')
        if not await job_store.update(
            job_id,
            {
                'status': 'queued',
                'private_attempt': private_attempt,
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
            expected_status=initial['status'],
            expected_created_at=created_at,
            expected_fields={'private_attempt': initial.get('private_attempt')},
        ):
            raise CheckpointConflict('Worker job record changed during attempt admission')

    async def update_job(updates: dict, *, expected_status: str | None = None) -> bool:
        return await job_store.update(
            job_id,
            updates,
            expected_status=expected_status,
            expected_created_at=created_at,
            expected_fields={'private_attempt': private_attempt} if checkpoints else None,
        )

    if checkpoints:
        verification_mode = 'verified'
    else:
        verification_mode = (initial.get('verification') or {}).get(
            'mode', 'verified' if preserve_source_wording else 'unverified'
        )
    verified = verification_mode == 'verified'
    evidence = SegmentVerification()
    warnings: list[dict] = []
    quality: dict = {}
    failure_code = 'JOB_FAILED'
    operation = 'Service could not complete synthesis'
    segment_count = 0
    verified_outcome = 'unavailable' if verified else 'skipped'
    verified_clips = reused_clips = generated_clips = 0

    def verification(status: str, failed_segments: list[int] | None = None) -> dict:
        report = evidence.report()
        if not verified:
            report.update(word_error_rate=None, checked_segments=0)
        return {
            'mode': verification_mode,
            'status': status,
            'wer_threshold': WER_THRESHOLD if verified else None,
            'failed_segments': failed_segments or [],
            'acoustic_metrics': quality or None,
            **report,
        }

    async def _check_status() -> None:
        """Wait for an in-process pause, or stop on a terminal transition."""
        deadline = loop.time() + 1800
        while True:
            if checkpoints:
                job = await asyncio.wait_for(
                    job_store.get(job_id, strict=True), checkpoints.remaining()
                )
                checkpoints.remaining()
                if (
                    not job
                    or job.get('status') not in ('queued', 'processing', 'paused')
                    or job.get('private_attempt') != private_attempt
                ):
                    raise WorkerStateUnknown(
                        'Worker state is unknown. Redis state could not be verified.'
                    )
            else:
                job = await job_store.get(job_id, strict=True)
            if (
                not job
                or job.get('status') in TERMINAL_STATES
                or job.get('created_at') != created_at
            ):
                raise JobDeletedError('Job was cancelled or removed')
            if job.get('status') != 'paused':
                return
            if loop.time() >= deadline:
                raise TimeoutError('Maximum pause duration exceeded')
            await asyncio.sleep(2)

    async def _private_segment(index, text, path, synthesize, reference_f0):
        nonlocal verified_clips, reused_clips, generated_clips
        await _check_status()
        reused = await asyncio.to_thread(
            checkpoints.restore_clip, index, text, Path(path), checkpoints.remaining()
        )
        if not reused:
            await _check_status()
            path = await synthesize()
        segment_evidence = SegmentVerification()
        try:
            [path] = await _quality_check_and_resynthesize(
                [path],
                [text],
                job_id,
                engine,
                loop,
                executor,
                generation_kwargs,
                reference_f0=reference_f0,
                require_wer_pass=True,
                voice_path=voice,
                evidence=segment_evidence,
            )
        except ChunkExhaustedError as exc:
            raise type(exc)(exc.message, index) from exc
        if 0 not in segment_evidence.wer_by_segment:
            raise VerificationUnavailableError('Transcript evidence is incomplete', index)
        evidence.wer_by_segment[index] = segment_evidence.wer_by_segment[0]
        replaced = bool(segment_evidence.regenerated_segments)
        if replaced:
            evidence.regenerated_segments.add(index)
        if not reused or replaced:
            await asyncio.to_thread(
                checkpoints.save_clip, index, text, Path(path), checkpoints.remaining()
            )
            generated_clips += 1
        else:
            reused_clips += 1
        verified_clips += 1
        await update_job({'verified_clips': verified_clips})
        return path

    async def _record_private_outcome(outcome: dict) -> None:
        try:
            checkpoints.record_outcome(outcome)
        except (OSError, CheckpointConflict) as exc:
            logger.error(
                'Cannot record the outcome of private job "%s" (%s). Inspect the attempt.',
                job_id,
                type(exc).__name__,
            )
            return
        try:
            if not await update_job(outcome):
                logger.warning(
                    'Private job "%s" retained its outcome after its Redis record changed.', job_id
                )
        except JobStoreError:
            logger.warning(
                'Private job "%s" retained its outcome after a Redis write error.', job_id
            )

    try:
        failure_code = 'ENGINE_UNAVAILABLE'
        operation = 'Synthesis engine did not become ready'
        if executor is None:
            raise RuntimeError('Executor unavailable')

        from app.core.tts_engine import get_engine_ready_event, get_tts_engine

        engine = get_tts_engine()
        if not engine.is_ready:
            await asyncio.wait_for(get_engine_ready_event().wait(), timeout=300.0)
        if not engine.is_ready:
            raise RuntimeError('Engine unavailable')

        generation_kwargs, _ = await get_effective_config()
        job_seed = int(hashlib.sha256(job_id.encode()).hexdigest()[:8], 16) % (2**31)
        generation_kwargs = {**generation_kwargs, 'seed': job_seed}

        async with get_gpu_semaphore():
            await _check_status()
            processing_started = time.time()
            if checkpoints:
                checkpoints.start_processing(MAX_JOB_DURATION_SECONDS)
            admission_budget = checkpoints.remaining() if checkpoints else None
            async with asyncio.timeout(admission_budget):
                start_updates = {
                    'status': 'processing',
                    'started_at': processing_started,
                    'model': SELECTED_TTS_MODEL,
                    'generation_config': {
                        **generation_kwargs,
                        'language': TTS_LANGUAGE,
                        'studio_segment_words': get_studio_segment_words(),
                        'best_of_n': ENGINE_CONFIG.best_of_n,
                        'mp3_bitrate': MP3_BITRATE,
                    },
                    'progress': {'phase': 'narration'},
                }
                while not await update_job(start_updates, expected_status='queued'):
                    current = await job_store.get(job_id, strict=True)
                    if not current or current['status'] != 'paused':
                        return
                    await _check_status()

                engine.uncancel_job(job_id)
                failure_code = 'OUTPUT_UNAVAILABLE'
                operation = 'Could not create the job workspace'
                if checkpoints:
                    job_dir = checkpoints.work
                    job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    work_dir = OUTPUT_DIR / '.work'
                    work_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    job_dir = Path(tempfile.mkdtemp(prefix=f'{job_id}-', dir=work_dir))
                raw_wav = str(job_dir / 'raw.wav')
                staged_mp3 = job_dir / 'final.mp3'
                failure_code = 'VOICE_REFERENCE_CHANGED'
                operation = 'Selected reference is missing or has changed. Submit a new job after checking the voice profile.'
                if checkpoints:
                    checkpoints.remaining()
                voice_options = (
                    {'temporary_job_id': job_id} if initial.get('temporary_voice') else {}
                )
                voice = await loop.run_in_executor(
                    executor,
                    lambda: get_voice_registry().identify(
                        initial.get('voice_profile', 'default'),
                        snapshot=job_dir / 'reference.wav',
                        validate=not initial.get('voice_reference_id'),
                        **voice_options,
                    ),
                )
                expected_reference = initial.get('voice_reference_id')
                if expected_reference and voice.reference_id != expected_reference:
                    if checkpoints:
                        raise CheckpointConflict('Voice reference identity changed')
                    raise RuntimeError('Voice reference identity changed')
                if checkpoints:
                    checkpoints.pin_profile(
                        {
                            'model': SELECTED_TTS_MODEL,
                            'device': DEVICE,
                            'precision': ENGINE_CONFIG.tts_precision,
                            'segment_words': get_studio_segment_words(),
                            'best_of_n': ENGINE_CONFIG.best_of_n,
                            'generation': generation_kwargs,
                            'voice': sha256_file(voice.path),
                            'reference_text': sha256_text(voice.transcript),
                        },
                        language=TTS_LANGUAGE,
                    )
                    await update_job(
                        {
                            'voice_profile': voice.profile,
                            'voice_reference_id': voice.reference_id,
                            'input_sha256': sha256_text(text),
                        }
                    )
                await _check_status()
            failure_code = 'SYNTHESIS_FAILED'
            operation = 'Speech synthesis failed'
            # Hard wall-clock limit — if the job hangs (stuck synthesis, OOM recovery,
            # CUDA driver issue), the semaphore would be held forever without this.
            # asyncio.timeout cancels the current task after MAX_JOB_DURATION_SECONDS,
            # which unblocks any awaiting run_in_executor call and releases the semaphore.
            try:
                processing_budget = (
                    checkpoints.remaining() if checkpoints else MAX_JOB_DURATION_SECONDS
                )
                async with asyncio.timeout(processing_budget):
                    reference_f0 = await loop.run_in_executor(
                        executor, engine.reference_f0_for, voice
                    )
                    # ─── PHASE 1: NARRATION ──────────────────────────────────────────
                    # Standalone scripts go straight to synthesis. The
                    # legacy rewrite completes before the segment plan is built.
                    await _check_status()
                    logger.info(f'[{job_id}] Phase 1: narration...')
                    if preserve_source_wording:
                        logger.info(f'[{job_id}] Source-preserving mode requested; skipping LLM')
                        narration = None
                    else:
                        try:
                            narration = get_narration_strategy()
                        except Exception:
                            warnings.append(
                                {
                                    'code': 'NARRATION_FALLBACK',
                                    'message': 'Rewrite service unavailable. Used the legacy normalization path.',
                                }
                            )
                            narration = None

                    chunk_wav_paths: list[str] = []
                    all_chunks: list[str] = []
                    narrated_segments: list[str] = []
                    total_words = 0

                    with _span('tts.narration'):
                        if narration is not None:
                            try:
                                async for segment in narration.narrate_iter(text):
                                    await _check_status()
                                    narrated_segments.append(segment)
                                logger.info(
                                    f'[{job_id}] Narration complete — '
                                    f'{len(narrated_segments)} segments'
                                )
                            except NarrationError:
                                raise  # critical truncation — do not fall back to raw text
                            except Exception:
                                warnings.append(
                                    {
                                        'code': 'NARRATION_FALLBACK',
                                        'message': 'Rewrite failed. Used the legacy normalization path.',
                                    }
                                )
                                from app.utils.normalize import normalize_for_narration

                                narrated_segments = [normalize_for_narration(text)]
                        else:
                            if preserve_source_wording:
                                narrated_segments = [text]
                            else:
                                from app.utils.normalize import normalize_for_narration

                                narrated_segments = [normalize_for_narration(text)]

                    full_narrated_text = '\n\n'.join(narrated_segments)
                    if not full_narrated_text.strip():
                        raise RuntimeError('Narrated text is empty')

                    total_words = len(full_narrated_text.split())
                    logger.info(f'[{job_id}] {total_words} narrated words')

                    # ─── PHASE 2: SYNTHESIS ──────────────────────────────────────────
                    # Exactly ONE synthesis path runs based on the final narrated word
                    # count. Choosing the path after narration (not before) is critical —
                    # we cannot know the output word count until the LLM finishes.
                    #
                    # seg_words is the studio-quality segment size per hardware tier
                    # (EngineConfig.studio_segment_words). Short segments (60-100 words)
                    # keep every synthesis call inside Qwen3-TTS's competent AR horizon,
                    # so voice timbre, pitch, and pacing stay stable throughout long
                    # narration. All segments condition on the same clean reference audio
                    # to anchor voice identity; AR drift is bounded
                    # per-segment and does not propagate across segment boundaries.
                    #
                    #  ≤ seg_words → single synthesis call (very short content)
                    #  > seg_words → multi-segment synthesis with crossfade concat
                    seg_words = get_studio_segment_words()
                    await _check_status()
                    await update_job({'progress': {'phase': 'synthesis'}})

                    with _span('tts.synthesis'):
                        if total_words <= seg_words:
                            # Rewrite mode inserts silence for legacy pause markers.
                            # Exact mode hands off the script as supplied.
                            logger.info(f'[{job_id}] Phase 2: single-shot ({total_words} words)')
                            from app.utils.text import clean_text_for_tts

                            single_shot_wav = str(job_dir / 'single_shot.wav')
                            synthesize = (
                                synthesize_single_shot_async
                                if preserve_source_wording
                                else synthesize_with_pauses
                            )

                            async def synthesize_short():
                                return await synthesize(
                                    text=full_narrated_text,
                                    output_path=single_shot_wav,
                                    job_id=job_id,
                                    generation_kwargs=generation_kwargs,
                                    voice_path=voice,
                                )

                            if checkpoints:
                                chunk_wav_paths = [
                                    await _private_segment(
                                        0,
                                        full_narrated_text,
                                        single_shot_wav,
                                        synthesize_short,
                                        reference_f0,
                                    )
                                ]
                            else:
                                chunk_wav_paths = [await synthesize_short()]
                            all_chunks = [
                                full_narrated_text
                                if preserve_source_wording
                                else clean_text_for_tts(full_narrated_text)
                            ]
                            segment_count = 1
                            logger.info(f'[{job_id}] Single-shot synthesis complete')
                        else:
                            # Long content: split at paragraph boundaries into short
                            # studio segments (~60-100 words per tier), synthesize each
                            # with consistent reference conditioning, then merge.
                            # Short segments keep every synthesis call inside Qwen3-TTS's
                            # competent AR horizon — voice timbre, pitch, and pacing stay
                            # stable because no call ever runs long enough to accumulate
                            # drift. Every segment conditions on the same clean reference
                            # rather than the previous segment's tail,
                            # so per-segment AR drift cannot propagate across boundaries.
                            from app.utils.text import clean_text_for_tts, split_into_large_segments

                            sentence_segments = split_into_large_segments(
                                full_narrated_text, seg_words
                            )
                            logger.info(
                                f'[{job_id}] Phase 2: segment synthesis '
                                f'({len(sentence_segments)} × ~{seg_words}-word segments)'
                            )
                            logger.info(
                                '[%s] Segment plan: %d segments, word counts: %s',
                                job_id,
                                len(sentence_segments),
                                [len(s.split()) for s in sentence_segments],
                            )

                            # A segment occasionally exceeds seg_words when a single sentence
                            # is long — don't preemptively fragment it. Sentence prosody is
                            # worth preserving even at 80-90 words (~35s, still well inside
                            # Qwen3-TTS's competent range). If an oversized segment does
                            # fail the acoustic gate, the response ladder's split step
                            # halves it at punctuation and retries.
                            _max_seg = max((len(s.split()) for s in sentence_segments), default=0)
                            if _max_seg > seg_words:
                                logger.info(
                                    '[%s] Longest segment: %d words (target %d); '
                                    'response ladder handles any acoustic drift',
                                    job_id,
                                    _max_seg,
                                    seg_words,
                                )

                            segment_wavs: list[str] = []
                            segment_texts: list[str] = []
                            n_variants = ENGINE_CONFIG.best_of_n

                            segment_count = len(sentence_segments)
                            await update_job(
                                {
                                    'progress': {
                                        'phase': 'synthesis',
                                        'segments_completed': 0,
                                        'segments_total': segment_count,
                                    }
                                },
                            )
                            for seg_idx, segment_text in enumerate(sentence_segments):
                                if not segment_text.strip():
                                    continue
                                await _check_status()
                                clean_seg = (
                                    segment_text
                                    if preserve_source_wording
                                    else clean_text_for_tts(segment_text)
                                )
                                if not clean_seg.strip():
                                    continue
                                segment_wav = str(job_dir / f'segment_{seg_idx:04d}.wav')

                                # Per-segment best-of-N: synthesize n_variants, score each
                                # on F0 drift + WER + drops + flatness, keep the best. On
                                # CPU tier n_variants=1, so this degrades cleanly to a
                                # single synth + score.
                                async def synthesize_segment(source=clean_seg, path=segment_wav):
                                    result, _ = await synthesize_best_of_n_async(
                                        text=source,
                                        output_path=path,
                                        n_variants=n_variants,
                                        reference_f0=reference_f0,
                                        job_id=job_id,
                                        generation_kwargs=generation_kwargs,
                                        voice_path=voice,
                                    )
                                    return result

                                if checkpoints:
                                    segment_path = await _private_segment(
                                        len(segment_wavs),
                                        clean_seg,
                                        segment_wav,
                                        synthesize_segment,
                                        reference_f0,
                                    )
                                else:
                                    segment_path = await synthesize_segment()
                                segment_wavs.append(segment_path)
                                segment_texts.append(clean_seg)
                                await update_job(
                                    {
                                        'progress': {
                                            'phase': 'synthesis',
                                            'segments_completed': len(segment_wavs),
                                            'segments_total': segment_count,
                                        }
                                    },
                                )
                                logger.info(
                                    f'[{job_id}] Segment {seg_idx + 1}'
                                    f'/{len(sentence_segments)} complete'
                                )

                            if not segment_wavs:
                                raise RuntimeError('Segment synthesis produced no audio files')

                            # Batch quality check: silence / duration / drop / drift / WER
                            # gates per segment, with strategy retries for failures.
                            await _check_status()
                            logger.info(
                                f'[{job_id}] Quality check on {len(segment_wavs)} segments...'
                            )
                            await update_job(
                                {
                                    'progress': {
                                        'phase': 'verification',
                                        'segments_completed': len(segment_wavs),
                                        'segments_total': segment_count,
                                    }
                                },
                            )
                            if not checkpoints:
                                segment_wavs = await _quality_check_and_resynthesize(
                                    segment_wavs,
                                    segment_texts,
                                    job_id,
                                    engine,
                                    loop,
                                    executor,
                                    generation_kwargs,
                                    reference_f0=reference_f0,
                                    require_wer_pass=verified,
                                    voice_path=voice,
                                    evidence=evidence,
                                )
                            prior_digests = (
                                [sha256_file(Path(path)) for path in segment_wavs]
                                if checkpoints
                                else []
                            )

                            await _check_status()
                            segment_wavs = await _check_segment_consistency(
                                segment_wavs,
                                segment_texts,
                                job_id,
                                engine,
                                loop,
                                executor,
                                generation_kwargs,
                                reference_f0=reference_f0,
                                require_wer_pass=verified,
                                voice_path=voice,
                                evidence=evidence,
                            )

                            if checkpoints:
                                for index, (path, source, previous) in enumerate(
                                    zip(segment_wavs, segment_texts, prior_digests, strict=True)
                                ):
                                    if sha256_file(Path(path)) != previous:
                                        await asyncio.to_thread(
                                            checkpoints.save_clip,
                                            index,
                                            source,
                                            Path(path),
                                            checkpoints.remaining(),
                                        )

                            if len(segment_wavs) > 1:
                                # Use the pause-based concat (NOT overlap-based).
                                # Studio-quality segments are independent — each
                                # synthesised from its own slice of text with no
                                # shared content at boundaries — so overlap-add
                                # reconstruction would crossfade unrelated speech
                                # from one segment with unrelated speech from the
                                # next, producing audible doubled voice. Pause-
                                # based concat inserts silence + crossfade-into-
                                # speech instead, giving natural pacing.
                                merged_wav = await loop.run_in_executor(
                                    executor,
                                    concatenate_audio_auto,
                                    segment_wavs,
                                    str(job_dir / 'merged.wav'),
                                )
                                chunk_wav_paths = [merged_wav]
                            else:
                                chunk_wav_paths = segment_wavs

                            # Single merged file — align metadata for concat step
                            all_chunks = [full_narrated_text]

                    if not chunk_wav_paths:
                        raise RuntimeError('No audio chunks were synthesized')

                    # Quality check for the single-shot path.
                    # Segment path already ran quality check before merging above.
                    if not checkpoints and total_words <= seg_words:
                        await _check_status()
                        logger.info(
                            f'[{job_id}] Quality check on {len(chunk_wav_paths)} audio file(s)...'
                        )
                        await update_job(
                            {
                                'progress': {
                                    'phase': 'verification',
                                    'segments_completed': 1,
                                    'segments_total': 1,
                                }
                            },
                        )
                        chunk_wav_paths = await _quality_check_and_resynthesize(
                            chunk_wav_paths,
                            all_chunks,
                            job_id,
                            engine,
                            loop,
                            executor,
                            generation_kwargs,
                            reference_f0=reference_f0,
                            require_wer_pass=verified,
                            voice_path=voice,
                            evidence=evidence,
                        )

                    if verified and len(evidence.wer_by_segment) != segment_count:
                        raise VerificationUnavailableError('Transcript evidence is incomplete', 0)

                    await _check_status()
                    await update_job(
                        {
                            'progress': {
                                'phase': 'mastering',
                                'segments_completed': segment_count,
                                'segments_total': segment_count,
                            }
                        },
                    )
                    shutil.copy2(chunk_wav_paths[0], raw_wav)

                    # Step 4.5: Neural speech enhancement (DeepFilterNet).
                    # Runs before mastering so LUFS normalization and the
                    # true-peak limiter act on the enhanced signal. Falls back
                    # silently to the unenhanced raw WAV when the package or
                    # model is unavailable — enhancement is a quality pass,
                    # never a correctness prerequisite.
                    await _check_status()
                    from app.domains.enhancement import enhance_audio

                    logger.info(f'[{job_id}] Applying neural speech enhancement...')
                    try:
                        await loop.run_in_executor(executor, enhance_audio, raw_wav, None)
                    except Exception as enh_exc:
                        logger.warning(
                            'Enhancement unavailable for job "%s" (%s); used original WAV',
                            job_id,
                            type(enh_exc).__name__,
                        )
                        warnings.append(
                            {
                                'code': 'ENHANCEMENT_UNAVAILABLE',
                                'message': 'Mastered the original WAV.',
                            }
                        )

                    # Step 5: Apply final mastering (tier-based LUFS, sample rate, bitrate)
                    await _check_status()
                    logger.info(f'[{job_id}] Applying final mastering...')
                    mastering_ok = await loop.run_in_executor(
                        executor,
                        apply_final_mastering,
                        raw_wav,
                        str(staged_mp3),
                    )

                    if not mastering_ok:
                        seg = _AudioSegment.from_wav(raw_wav)
                        seg.export(staged_mp3, format='mp3', bitrate=MP3_BITRATE)
                        warnings.append(
                            {
                                'code': 'MASTERING_FALLBACK',
                                'message': 'Used raw MP3 export after mastering failed.',
                            }
                        )

            except asyncio.TimeoutError as exc:
                if checkpoints:
                    raise
                failure_code = 'JOB_TIMEOUT'
                operation = 'Job exceeded the maximum processing duration'
                raise RuntimeError(operation) from exc

        private_completion = None
        validation_budget = checkpoints.remaining() if checkpoints else None
        async with asyncio.timeout(validation_budget):
            failure_code = 'ARTIFACT_INVALID'
            operation = 'Generated MP3 is missing, empty or undecodable'
            audio_seconds, size, checksum = await loop.run_in_executor(
                executor, inspect_mp3, staged_mp3
            )

            failure_code = 'VERIFICATION_FAILED'
            operation = 'Final audio did not meet acoustic thresholds'
            quality = (
                await loop.run_in_executor(executor, validate_audio_quality, str(staged_mp3)) or {}
            )
            quality = {key: value for key, value in quality.items() if math.isfinite(value)}
            thresholds = {'true_peak_dbfs', 'integrated_lufs', 'long_silence_gaps_count'}
            if verified and not thresholds <= quality.keys():
                failure_code = 'VERIFICATION_UNAVAILABLE'
                operation = 'Final acoustic measurements were incomplete'
                raise RuntimeError(operation)
            if (
                quality.get('true_peak_dbfs', -1.0) > -1.0
                or abs(quality.get('integrated_lufs', float(TARGET_LUFS)) - float(TARGET_LUFS))
                > 3.0
                or quality.get('long_silence_gaps_count', 0) > 3
            ):
                raise RuntimeError(operation)
            verified_outcome = 'passed' if verified else 'skipped'

            if checkpoints:
                await _check_status()
                preview, preview_checksum = await asyncio.to_thread(
                    checkpoints.finish, staged_mp3, Path(raw_wav)
                )
                if preview_checksum != checksum:
                    raise InvalidArtifactError('Private preview changed after validation')
                finished = time.time()
                duration = finished - processing_started
                private_completion = {
                    'status': 'completed',
                    'error': None,
                    'local_path': str(preview),
                    'artifact_sha256': checksum,
                    'artifact': {
                        'format': 'mp3',
                        'size_bytes': size,
                        'sha256': checksum,
                        'download_url': f'/tts/download/{job_id}',
                    },
                    'completed_at': finished,
                    'duration_seconds': finished - start_time,
                    'processing_seconds': duration,
                    'audio_duration_seconds': audio_seconds,
                    'verification': verification(verified_outcome),
                    'verified_clips': verified_clips,
                    'reused_clips': reused_clips,
                    'generated_clips': generated_clips,
                    'safe_to_resume': False,
                    'progress': {
                        'phase': 'completed',
                        'segments_completed': segment_count,
                        'segments_total': segment_count,
                    },
                }
        if private_completion is not None:
            await _record_private_outcome(private_completion)
            return

        await _check_status()
        failure_code = 'STORAGE_UPLOAD_FAILED'
        operation = 'Could not store the generated MP3'
        artifact_dir = OUTPUT_DIR / ARTIFACT_DIR_NAME
        artifact_dir.mkdir(mode=0o700, exist_ok=True)
        published_path = artifact_dir / f'{job_dir.name}.mp3'
        # Record the cleanup path before creating the durable link. A restart
        # or an uncertain completion write can leave the job processing.
        upload = {
            'local_path': str(published_path),
            'progress': {
                'phase': 'upload',
                'segments_completed': segment_count,
                'segments_total': segment_count,
            },
        }
        while not await update_job(upload, expected_status='processing'):
            await _check_status()
        with _span('tts.storage_upload'):
            backend = get_storage_backend()
            audio_uri = await asyncio.wait_for(
                backend.upload(staged_mp3, job_id, site_slug, storage_path=gcs_object_path),
                timeout=300,
            )
        if not audio_uri:
            raise StorageUploadError('Storage backend returned no artifact location')

        await _check_status()
        published_path.hardlink_to(staged_mp3)
        final_mp3 = published_path
        finished = time.time()
        duration = finished - processing_started
        completed = {
            'status': 'completed',
            'text': None,
            'reference_transcript': None,
            'audio_uri': audio_uri,
            'gcs_uri': audio_uri,
            'local_path': str(final_mp3),
            'completed_at': finished,
            'duration_seconds': finished - start_time,
            'processing_seconds': duration,
            'audio_duration_seconds': audio_seconds,
            'verification': verification(verified_outcome),
            'artifact': {
                'format': 'mp3',
                'size_bytes': size,
                'sha256': checksum,
                'download_url': f'/tts/download/{job_id}',
            },
            'warnings': warnings,
            'progress': {
                'phase': 'completed',
                'segments_completed': segment_count,
                'segments_total': segment_count,
            },
        }
        while not await update_job(completed, expected_status='processing'):
            await _check_status()

    except asyncio.CancelledError:
        if checkpoints:
            checkpoints.uncertain = True
            if engine is not None:
                engine.cancel_job(job_id)
        raise
    except JobDeletedError:
        if final_mp3 is not None:
            final_mp3.unlink(missing_ok=True)
        logger.info('Stopped synthesis for cancelled or removed job "%s"', job_id)
        return
    except Exception as exc:
        if checkpoints:
            if isinstance(exc, asyncio.TimeoutError):
                checkpoints.uncertain = True
                if engine is not None:
                    engine.cancel_job(job_id)
                exc = NarrationStopped(
                    'Application runtime limit reached; reconcile after worker restart'
                )
            exhausted = checkpoints.attempt >= MAX_PRIVATE_ATTEMPTS
            unknown = isinstance(exc, (WorkerStateUnknown, JobStoreError))
            stopped = isinstance(exc, NarrationStopped) or exhausted
            reason = str(exc)[:400]
            if isinstance(exc, JobStoreError):
                reason = 'Worker state is unknown. Redis state could not be verified.'
            if exhausted and not isinstance(exc, NarrationStopped):
                reason = f'Narration attempt limit reached: {reason}'
            status = 'stopped' if stopped else 'blocked'
            logger.warning(
                'Private job "%s" reached "%s" (%s).', job_id, status, type(exc).__name__
            )
            await _record_private_outcome(
                {
                    'status': status,
                    'error': reason,
                    'safe_to_resume': (
                        not checkpoints.uncertain
                        and not exhausted
                        and not unknown
                        and not isinstance(exc, CheckpointConflict)
                    ),
                    'verified_clips': verified_clips,
                    'completed_at': time.time(),
                    'duration_seconds': time.time() - start_time,
                    '_worker_state_unknown': unknown,
                    'artifact': None,
                    'verification': None,
                }
            )
            return
        failed_segments = []
        if isinstance(exc, ChunkExhaustedError):
            failed_segments = [exc.chunk_idx]
            if isinstance(exc, VerificationUnavailableError):
                failure_code = 'VERIFICATION_UNAVAILABLE'
                operation = 'A required transcript or acoustic measurement was unavailable'
            else:
                failure_code = 'VERIFICATION_FAILED'
                operation = 'A segment did not pass quality checks after recovery'
        elif isinstance(exc, InvalidArtifactError):
            failure_code = 'ARTIFACT_INVALID'
            operation = exc.message
        elif isinstance(exc, NarrationError):
            failure_code = 'NARRATION_FAILED'
            operation = 'Rewrite failed its completeness check'

        logger.error(
            'Job "%s" failed with "%s" (%s). Inspect job status before retrying.',
            job_id,
            failure_code,
            type(exc).__name__,
        )
        finished = time.time()
        failed = {
            'status': 'failed',
            'text': None,
            'reference_transcript': None,
            'error': operation,
            'error_code': failure_code,
            'completed_at': finished,
            'duration_seconds': finished - start_time,
            'processing_seconds': finished - processing_started if processing_started else None,
            'warnings': warnings,
        }
        if verified and failure_code in ('VERIFICATION_FAILED', 'ARTIFACT_INVALID'):
            verified_outcome = 'failed'
        failed['verification'] = verification(verified_outcome, failed_segments)
        current = await job_store.get(job_id, strict=True)
        failure_recorded = False
        if (
            current
            and current.get('created_at') == created_at
            and current.get('status') not in TERMINAL_STATES
        ):
            failure_recorded = await update_job(failed, expected_status=current.get('status'))
            if not failure_recorded:
                current = await job_store.get(job_id, strict=True)
        if final_mp3 is not None and (
            failure_recorded
            or not current
            or current.get('created_at') != created_at
            or current.get('status') in TERMINAL_STATES - {'completed'}
        ):
            final_mp3.unlink(missing_ok=True)
        if failure_recorded:
            from app.api.routes.metrics import record_job_failed

            record_job_failed()
            await notify_job_failed(job_id, operation)
        return
    finally:
        if job_dir is not None and not (checkpoints and checkpoints.uncertain):
            engine.uncancel_job(job_id)
            cleanup_chunk_files(job_dir, job_id)

    from app.api.routes.metrics import record_job_completed

    record_job_completed(duration)
    logger.info(
        'Job "%s" completed in %.1f seconds with %d segment(s)', job_id, duration, segment_count
    )
    await notify_job_completed(job_id, audio_uri)
