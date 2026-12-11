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
Health check API routes.

Endpoints for service health monitoring, Kubernetes probes, and debugging.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Response

from app.cache.redis_cache import get_cache
from app.config import DEVICE, MAX_WORKERS, STORAGE_BACKEND, VOICE_SAMPLE_PATH
from app.core.hardware import ENGINE_CONFIG, get_hardware_info
from app.core.tts_engine import get_tts_engine
from app.domains.job.notification import get_http_client
from app.domains.job.store import get_job_store
from app.domains.storage import get_storage_backend
from app.domains.synthesis.service import get_executor
from app.domains.voices.registry import get_voice_registry
from app.models.schemas import HealthResponse, ReadinessResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=['Health'])


@router.get(
    '/health',
    response_model=HealthResponse,
    summary='Health check',
    description='Returns service health status and component information.',
)
async def health() -> HealthResponse:
    """Health check endpoint for Docker and load balancers."""
    voice_ok = Path(VOICE_SAMPLE_PATH).exists()
    voice_dir = Path(VOICE_SAMPLE_PATH).parent
    reference_audio_present = voice_ok
    reference_text_present = (voice_dir / 'reference.txt').exists()
    engine = get_tts_engine()
    model_ok = engine.is_ready
    tts_engine_ready = engine.is_ready
    is_healthy = get_voice_registry().has_references() and model_ok

    job_store = get_job_store()
    jobs_count = -1
    try:
        jobs_count = await job_store.count()
    except Exception as exc:
        logger.error(f'Error listing jobs in health check: {exc}')

    executor = get_executor()
    storage = get_storage_backend()

    return HealthResponse(
        status='healthy' if is_healthy else 'degraded',
        device=DEVICE,
        model=ENGINE_CONFIG.tts_model,
        voice_sample=voice_ok,
        model_loaded=model_ok,
        reference_audio_present=reference_audio_present,
        reference_text_present=reference_text_present,
        tts_engine_ready=tts_engine_ready,
        job_store=job_store.storage_type,
        jobs_count=jobs_count,
        max_workers=MAX_WORKERS,
        executor_active=executor is not None,
        gcs_client_active=storage is not None,
        hardware_tier=ENGINE_CONFIG.tier.value,
        tts_model=ENGINE_CONFIG.tts_model,
        llm_model=ENGINE_CONFIG.llm_model,
    )


@router.get(
    '/health/ready',
    summary='Readiness probe',
    response_model=ReadinessResponse,
    response_model_exclude_none=True,
    description='Returns 200 when the model is loaded. Voice availability is reported separately.',
    responses={503: {'model': ReadinessResponse, 'description': 'Model not yet available'}},
)
async def readiness(response: Response) -> dict[str, Any]:
    """Kubernetes readiness probe endpoint."""
    engine = get_tts_engine()

    if not engine.is_ready:
        response.status_code = 503
        return {'ready': False, 'reason': 'TTS engine not loaded'}

    return {'ready': True, 'voice_available': get_voice_registry().has_references()}


@router.get(
    '/health/live',
    summary='Liveness probe',
    description='Kubernetes liveness probe. Returns 200 if the service process is running.',
)
async def liveness() -> dict[str, bool]:
    """Kubernetes liveness probe endpoint."""
    return {'alive': True}


@router.get(
    '/health/detailed',
    summary='Detailed health',
    description='Returns detailed component-level health information for debugging.',
)
async def detailed_health() -> dict[str, Any]:
    """Detailed health check with component-level status."""
    engine = get_tts_engine()
    engine_status = {'is_ready': engine.is_ready}

    job_store = get_job_store()
    try:
        jobs_count = await job_store.count()
        job_store_status = {
            'type': job_store.storage_type,
            'connected': True,
            'jobs_count': jobs_count,
        }
    except Exception as exc:
        job_store_status = {
            'type': job_store.storage_type,
            'connected': False,
            'error': str(exc),
        }

    executor = get_executor()
    storage = get_storage_backend()
    http_client = get_http_client()

    voice_path = Path(VOICE_SAMPLE_PATH)
    voice_exists = voice_path.exists()
    try:
        voice_size = voice_path.stat().st_size if voice_exists else 0
    except OSError:
        voice_size = 0
    voice_status = {
        'path': VOICE_SAMPLE_PATH,
        'exists': voice_exists,
        'size_bytes': voice_size,
    }

    is_healthy = engine_status.get('is_ready', False) and voice_status['exists']

    return {
        'status': 'healthy' if is_healthy else 'degraded',
        'components': {
            'tts_engine': engine_status,
            'job_store': job_store_status,
            'executor': {'active': executor is not None, 'max_workers': MAX_WORKERS},
            'storage': {'enabled': storage is not None, 'backend': STORAGE_BACKEND},
            'http_client': {'enabled': http_client is not None},
            'voice_sample': voice_status,
        },
    }


@router.get(
    '/health/dependencies',
    summary='Dependency health check',
    description='Returns status of all service dependencies: cache, storage, and hardware.',
)
async def dependency_health() -> dict[str, Any]:
    """
    Health check with dependency status.

    Returns:
        JSON with status of each dependency:
        - cache: Redis connection status
        - storage: Storage backend status
        - hardware: Hardware detection status
    """
    health: dict[str, Any] = {
        'status': 'ready',
        'service': 'ghost-narrator-tts',
        'dependencies': {},
    }

    try:
        cache = get_cache()
        if cache.is_available:
            health['dependencies']['cache'] = {'status': 'healthy', 'type': 'redis'}
        else:
            health['dependencies']['cache'] = {
                'status': 'unhealthy',
                'type': 'redis',
                'reason': 'not available',
            }
            health['status'] = 'degraded'
    except Exception as e:
        health['dependencies']['cache'] = {'status': 'unhealthy', 'error': str(e)}
        health['status'] = 'degraded'

    try:
        storage = get_storage_backend()
        health['dependencies']['storage'] = {
            'status': 'healthy',
            'type': storage.__class__.__name__,
        }
    except Exception as e:
        health['dependencies']['storage'] = {'status': 'unhealthy', 'error': str(e)}
        health['status'] = 'degraded'

    try:
        hw_info = get_hardware_info()
        health['dependencies']['hardware'] = {
            'status': 'healthy',
            'tier': hw_info.tier.value if hasattr(hw_info, 'tier') else 'unknown',
            'has_gpu': hw_info.has_gpu if hasattr(hw_info, 'has_gpu') else False,
        }
    except Exception as e:
        health['dependencies']['hardware'] = {'status': 'unhealthy', 'error': str(e)}

    return health
