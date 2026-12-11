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
Studio-Quality Text-to-Speech REST API.

Built on Qwen3-TTS + FastAPI.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional

from fastapi import FastAPI
from app import __version__
from app.api.middleware import APIVersionMiddleware
from app.api.rate_limit_middleware.rate_limit import RateLimitMiddleware
from app.api.routes import health, tts, config as config_router
from app.api.routes import metrics as metrics_router
from app.cache.redis_cache import get_cache
from app.config import GCS_BUCKET_NAME, MAX_WORKERS, REDIS_URL, OUTPUT_DIR, validate_config
from app.core.logging import setup_logging
from app.core.tts_engine import get_engine_ready_event, initialize_tts_engine
from app.domains.job.checkpoints import PRIVATE_NARRATION_DIR
from app.domains.job.store import get_job_store, initialize_job_store
from app.domains.job.notification import close_http_client, initialize_http_client
from app.domains.storage import cleanup_gcs_client, initialize_gcs_client
from app.domains.synthesis.service import initialize_executor, shutdown_executor

logger = logging.getLogger(__name__)

# OpenTelemetry instrumentation - optional
try:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    OPENTELEMETRY_AVAILABLE = True
except ImportError:
    OPENTELEMETRY_AVAILABLE = False

# Module-level reference to the background model loader task.
# Stored here to prevent it from being garbage collected and to allow
# cancellation on shutdown.
_model_loader_task: Optional[asyncio.Task] = None


TAGS_METADATA = [
    {
        'name': 'TTS',
        'description': 'Text-to-Speech synthesis and job management.',
    },
    {
        'name': 'Health',
        'description': 'Health checks and readiness probes.',
    },
    {
        'name': 'Config',
        'description': 'TTS generation parameter configuration (Redis-backed, persists restarts).',
    },
    {
        'name': 'Voices',
        'description': (
            'Voice profile management. Upload a WAV file to register a named voice profile, '
            'then reference it by name in synthesis requests via `voice_profile`.'
        ),
    },
    {
        'name': 'Monitoring',
        'description': 'Prometheus metrics. Scrape `/metrics` with your collector.',
    },
]

API_DESCRIPTION = """
Studio-quality Text-to-Speech API powered by **Qwen3-TTS**.

Submit text, get back a narrated MP3 — asynchronously, at any length,
in your cloned voice.

## How it works

1. **POST** `/tts/generate` with your text → receive a `job_id` immediately
2. **GET** `/tts/status/{job_id}` to poll until `status` is `completed`
3. Audio is uploaded to your configured storage backend (local, GCS, or S3)

## Authentication

All `/tts/*`, `/tts/config/*`, and `/voices/*` endpoints require a
Bearer token. Click **Authorize** and enter your `TTS_API_KEY` value.

```
Authorization: Bearer <your-TTS_API_KEY>
```

Health and metrics endpoints are open — no token required.

## Hardware tiers

The service auto-selects TTS and LLM models based on available GPU VRAM
at startup. Check `/health` to see which tier and models are active.
"""


async def _background_model_loader():
    """Load the TTS model in a background thread executor."""
    logger.info('Starting background model loading...')
    loop = asyncio.get_running_loop()
    try:
        # Run blocking initialization in a separate thread
        await loop.run_in_executor(None, initialize_tts_engine)
        # Set the ready event here, from the event loop thread — asyncio.Event.set()
        # is not thread-safe and must not be called from within run_in_executor workers.
        ready_event = get_engine_ready_event()
        if not ready_event.is_set():
            ready_event.set()
        logger.info('TTS engine initialized successfully (background)')
    except Exception as exc:
        logger.error(f'Failed to initialize TTS engine (background): {exc}')


def _clean_output_directory() -> None:
    try:
        if OUTPUT_DIR.exists():
            for item in OUTPUT_DIR.iterdir():
                if item.name == PRIVATE_NARRATION_DIR:
                    continue
                try:
                    if item.is_dir():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                except Exception as e:
                    logger.warning(f'Failed to cleanup orphaned file {item}: {e}')
        else:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        logger.info('Cleaned up orphaned files in output directory')
    except Exception as exc:
        logger.warning(f'Output directory cleanup failed: {exc}')


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan manager for startup and shutdown."""
    global _model_loader_task

    setup_logging()

    # Fail fast on configuration errors before any other startup
    validate_config()

    logger.info('Starting TTS service...')

    # Start model loading in the background so the API comes up immediately.
    # Store the task reference to prevent GC and to allow cancellation on shutdown.
    _model_loader_task = asyncio.create_task(_background_model_loader())

    _clean_output_directory()

    try:
        await initialize_job_store(REDIS_URL)
        logger.info('Job store initialized')
    except Exception as exc:
        logger.error(f'Failed to initialize job store: {exc}')
        raise

    # Reap orphaned jobs from the previous process. Runs before request
    # handlers register, so no race with new submissions. Wrapped in
    # try/except: a reaper failure must not block startup — the system
    # worked before this hook existed and can survive its absence.
    try:
        from app.domains.job.store import reap_orphaned_jobs

        counts = await reap_orphaned_jobs(get_job_store())
        if counts:
            details = ', '.join(f'{k}={v}' for k, v in sorted(counts.items()))
            logger.info('Reaped %d orphan(s): %s', sum(counts.values()), details)
        else:
            logger.info('Reaped 0 orphans on startup')
    except Exception as exc:
        logger.warning('Orphan reaper failed (continuing startup): %s', exc)

    try:
        from app.domains.tts_config.store import initialize as initialize_tts_config_store

        await initialize_tts_config_store(REDIS_URL)
    except Exception as exc:
        logger.warning(f'TTS config store initialization failed (non-fatal): {exc}')

    if GCS_BUCKET_NAME:
        try:
            initialize_gcs_client()
            logger.info('GCS client initialized')
        except Exception as exc:
            logger.warning(f'GCS client initialization failed (non-fatal): {exc}')

    try:
        cache = get_cache()
        if cache.is_available:
            logger.info('Cache initialized')
        else:
            logger.warning('Cache not available, running without caching')
    except Exception as exc:
        logger.warning(f'Cache initialization failed (non-fatal): {exc}')

    try:
        initialize_executor(MAX_WORKERS)
        logger.info(f'Thread pool executor initialized with {MAX_WORKERS} workers')
    except Exception as exc:
        logger.error(f'Failed to initialize executor: {exc}')
        raise

    try:
        initialize_http_client()
        logger.info('HTTP client initialized')
    except Exception as exc:
        logger.warning(f'HTTP client initialization failed (non-fatal): {exc}')

    logger.info('TTS service startup complete (model loading in background)')

    yield

    logger.info('Shutting down TTS service...')

    # Cancel background model loader if still running
    if _model_loader_task and not _model_loader_task.done():
        _model_loader_task.cancel()
        try:
            await _model_loader_task
        except asyncio.CancelledError:
            logger.info('Background model loader task cancelled')

    try:
        job_store = get_job_store()
        await job_store.close()
        logger.info('Job store closed')
    except Exception as exc:
        logger.error(f'Error closing job store: {exc}')

    try:
        shutdown_executor(wait=True, cancel_futures=True)
        logger.info('Thread pool executor shut down')
    except Exception as exc:
        logger.error(f'Error shutting down executor: {exc}')

    try:
        await close_http_client()
        logger.info('HTTP client closed')
    except Exception as exc:
        logger.error(f'Error closing HTTP client: {exc}')

    try:
        cleanup_gcs_client()
        logger.info('GCS client cleaned up')
    except Exception as exc:
        logger.error(f'Error cleaning up GCS client: {exc}')

    logger.info('TTS service shutdown complete')


app = FastAPI(
    title='Ghost Narrator TTS API',
    summary='Voice-cloning Text-to-Speech service for Ghost CMS',
    description=API_DESCRIPTION,
    version=__version__,
    lifespan=lifespan,
    openapi_tags=TAGS_METADATA,
    license_info={
        'name': 'MIT',
        'url': 'https://opensource.org/licenses/MIT',
    },
)

app.add_middleware(APIVersionMiddleware, default_version='v1')
app.add_middleware(RateLimitMiddleware, requests_per_minute=60)

app.include_router(health.router)
app.include_router(tts.router)
app.include_router(config_router.router)

# Lazy import voices router - check for python-multipart first
try:
    import python_multipart  # noqa: F401 - just check availability
    from app.api.routes.voices import router as voices_router

    app.include_router(voices_router)
except ImportError:
    logger.warning('Voices endpoint not available: python-multipart not installed')

app.include_router(metrics_router.router)

if OPENTELEMETRY_AVAILABLE:
    FastAPIInstrumentor.instrument_app(app)


if __name__ == '__main__':
    import uvicorn

    uvicorn.run(
        'app.main:app',
        host='0.0.0.0',
        port=8020,
        reload=False,
        log_level='info',
    )
