# Vinci Narrator TTS service and API

The FastAPI service uses **Qwen3-TTS** to generate MP3s from text and an authorized reference recording.

## Python Version

This service requires **Python 3.12**. Use Docker (recommended) which handles the correct Python version automatically.

## Build information

The maintained container path uses CUDA on amd64 Linux. The application also has a CPU tier that needs a compatible runtime. The November 2026 L4 trial took about eight minutes to build and used about 61 GB after image build and model setup. Size disk, host RAM and VRAM for the selected model and workload. The [quick start](QUICKSTART.md#start-an-isolated-server) lists the host prerequisites.

## Quick start

Use the [standalone quick start](QUICKSTART.md) for a private install and first MP3. Existing Ghost workflows use [the legacy integration guide](../n8n/SETUP_GUIDE.md).

## Build Troubleshooting

### Common Build Errors

#### 1. Out of Memory During Build

**Symptom:**
```
Killed
The command '/bin/sh -c ...' returned a non-zero code: 137
```

**Solution:**
Check the Linux Docker host’s memory and the build process limits. Retry within the approved host budget after identifying which stage ran out of memory.

#### 2. Disk Space Error

**Symptom:**
```
no space left on device
```

Use `docker system df` and `df -h` to identify which filesystem is full. Keep Redis, voice, model cache and output volumes. Use the host's retention process to reclaim verified disposable build cache.

#### 3. Network Timeout

**Solution:**
1. Check internet connection
2. Retry the build (timeout settings are already configured in Dockerfile)

### Manual Build (Detailed Output)

```bash
cd tts-service
docker build --progress=plain -t vinci-narrator-tts:local .
```

### Build architecture

The Dockerfile builds a FlashAttention wheel against the CUDA/PyTorch image, uses uv to install the service dependencies, and checks critical imports. Model weights load on service startup. The standalone deployment keeps the model cache in a named volume.

## Local development

Use the recommended [standalone installer](QUICKSTART.md) from the repository root. For a compatible native service development environment, run the following from `tts-service/`. Set `REDIS_URL` to the authorized local Redis instance when testing restart behavior.

```bash
python3.12 -m venv venv
source venv/bin/activate
uv pip install -r requirements.txt
export TTS_API_KEY="$(openssl rand -hex 32)"
uvicorn app.main:app --host 127.0.0.1 --port 8020 --reload
```

## Architecture

### How It Works

1. **POST /tts/generate** - Submit text for TTS generation
2. Background processing:
   - Uses x-vector cloning when reference text is empty, or ICL cloning when `VOICE_SAMPLE_REF_TEXT` contains an exact transcript
   - Generates semantic tokens using Qwen3-TTS model
   - Decodes high-fidelity audio
   - Concatenates chunks into single MP3 file
   - Uploads to configured storage backend
   - Notifies n8n via callback webhook
3. **GET /tts/status/{job_id}** - Poll job status
4. **GET /tts/download/{job_id}** - Download generated audio

### Key Features

- **Voice cloning**: Synthesis from an authorized reference recording
- **Automatic chunking**: Handles long texts by splitting at sentence boundaries
- **GPU acceleration**: Optional CUDA support for faster generation
- **Flexible storage**: Local, GCS, or S3 backends
- **Async processing**: Non-blocking background jobs with status polling

## API Endpoints

Read the running server's `/openapi.json` for available routes and request fields. Supply `Authorization: Bearer <TTS_API_KEY>` on `/tts/*` and `/voices/*`. Health and readiness are public within the private deployment.

For exact wording, send UTF-8 narration-ready prose with `preserve_source_wording: true`. A version with named-voice and artifact evidence accepts `voice_profile` and `verification_mode: "verified"`. On that API, register the authorized WAV with `POST /voices/upload?name=PROFILE&overwrite=false` (multipart field `file`), then submit, poll and use the MP3 download route recorded in the completed job's artifact metadata. Check the verification verdict and artifact SHA-256 and size. The [CLI reference](../cli/README.md#earlier-server-revisions) covers the compatibility limits of earlier revisions.

### Generate Audio

```bash
POST /tts/generate
Content-Type: application/json

{
  "text": "Your long article text here...",
  "job_id": "optional-custom-id",
  "site_slug": "my-site",
  "storage_path": "audio/articles/my-site/optional-custom-id.mp3",
  "preserve_source_wording": true
}
```

On earlier servers, `preserve_source_wording` defaults to `false`. A compatible standalone server defaults to source-preserving, verified generation. In a deployment configured with the legacy n8n callback, omitted fields preserve the legacy rewrite and unverified defaults. Explicit `preserve_source_wording: true` and `verification_mode: "verified"` select the strict path. When `preserve_source_wording` is true, the service bypasses the narration LLM and sends the supplied plain text directly to synthesis. Use it only after the caller has made tables, links and other non-spoken structures narration-ready. This mode also fails closed when Whisper ASR is unavailable. A retry that passes acoustic checks but still exceeds the transcript WER threshold continues through the remaining response-ladder strategies; the job fails if none is transcript-safe. Loudness-consistency replacements are rechecked the same way, so an acoustic-only retry is never enough. Whisper long-form audio is retried with timestamp generation enabled; a second ASR failure remains unavailable and therefore fails a strict job.

### Check Status

```bash
GET /tts/status/{job_id}

Response:
{
  "job_id": "abc123",
  "status": "processing|completed|failed",
  "gcs_uri": "/app/output/abc123.mp3",
  "error": null
}
```

### Download Audio

```bash
GET /tts/download/{job_id}

Returns: MP3 file (audio/mpeg)
```

### Health Check

```bash
GET /health

Response:
{
  "status": "healthy",
  "device": "cpu",
  "model": "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
  "voice_sample": true,
  "model_loaded": true,
  "reference_audio_present": true,
  "reference_text_present": true,
  "tts_engine_ready": true,
  "job_store": "redis",
  "jobs_count": 0,
  "max_workers": 4,
  "executor_active": true,
  "gcs_client_active": true,
  "hardware_tier": "cpu_only",
  "tts_model": "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
  "llm_model": "qwen3.5:2b"
}
```

### Additional Health Endpoints

```bash
GET /health/ready    # Model readiness; compatible revisions also return voice_available
GET /health/live     # Kubernetes liveness probe — returns {"alive": true} if service is responsive
GET /health/detailed # Component-level breakdown for debugging
```

### Job Management

```bash
POST /tts/pause/{job_id}    # Pause an active job
POST /tts/resume/{job_id}   # Resume a paused job
DELETE /tts/{job_id}?cancel_only=true  # Cancel active work while retaining the job record
DELETE /tts/{job_id}        # Legacy deletion; may remove job records and files
GET /tts/jobs               # List all jobs
```

## Voice Sample Requirements

Place your reference voice WAV file in `./voices/default/reference.wav`:

- **Duration**: 5-60 seconds (optimal 45+)
- **Format**: WAV, 22.05 kHz, mono, 16-bit PCM
- **Quality**: Clear speech, no background noise
- **Content**: Natural speaking, varied intonation
- **Language**: Must match `TTS_LANGUAGE` setting

### Creating a Good Voice Sample

```bash
# Convert any audio to proper format with ffmpeg
ffmpeg -i input.mp3 -ar 22050 -ac 1 -c:a pcm_s16le voices/default/reference.wav

# Trim to 45 seconds starting at 10 seconds
ffmpeg -i input.wav -ss 10 -t 45 -ar 22050 -ac 1 -c:a pcm_s16le voices/default/reference.wav

# Verify format
ffprobe -v quiet -show_entries stream=codec_name,sample_rate,channels \
  -of default=noprint_wrappers=1 voices/default/reference.wav
# Expected: codec_name=pcm_s16le, sample_rate=22050, channels=1
```

### Resumable private jobs

Checkpointing is off by default. On an approved single private worker, it requires
`PRIVATE_NARRATION_RESUME_ENABLED=true`, durable Redis, a persistent local output
volume, and the existing API authentication. This worker holds new submissions
when Redis admission is unavailable, including submissions without checkpoints,
so both modes share one job ID authority. Submit one exact script to
`POST /tts/generate` with an explicit `job_id`, `article_sha256`, and
`preserve_source_wording: true`. Use the default voice and omit `storage_path`.
The article digest binds the job to the caller's selected revision. The caller
checks article approval and current source freshness.

Use `GET /tts/status/{job_id}` for progress. The worker saves each terminal
outcome in the attempt receipt before updating Redis. An exact status read can
recover that outcome after Redis returns. If the worker state cannot be verified,
the status shows a blocked job with `safe_to_resume: false`. A Redis admission
without a confirmed worker claim reports unknown. A claimed job abandoned before
its processing state reached Redis also holds. The attempt receipt stores the
application deadline so stale queue status cannot conceal an expired attempt.
An application timeout after the first accepted clip can return this status.

```json
{
  "job_id": "fixture-article",
  "status": "stopped",
  "verified_clips": 1,
  "error": "Application runtime limit reached; reconcile after worker restart",
  "safe_to_resume": false
}
```

The verified count records accepted clips before the stop. Retry with the existing
`POST /tts/resume/{job_id}` only after reconciling the previous attempt. The
response reports `admitting` while the background worker confirms the retry
in Redis. If confirmation fails before synthesis, the attempt still counts
toward the limit. Poll after Redis returns. If the worker can verify the same
job record and still has an attempt available, status allows another explicit
resume. If its local outcome could not be recorded, reconcile before retrying.
A timed-out executor can still be running, so the active worker retains its lock
until process exit. An explicit resume after restart checks the observed attempt and its
eligibility under the lock before reusing any clip. A completed attempt cannot
be reopened. The worker allows three attempts per job, including the
initial attempt. It checks the application deadline before starting each segment.
An independent worker shutdown deadline is required for real runs.

The runner stores verified WAVs and their receipts under the private output volume.
Recovery checks article, script, profile, language, segment and audio digests before reuse.
Older clips without a recorded synthesis language are kept for review and generated again.
On `completed`, authenticated `GET /tts/download/{job_id}` serves the local MP3.
The status includes its checksum and the reused and generated clip counts. The
worker verifies a full decode and checks duration against the assembly before
completion. A missing or changed MP3 is held on read. This mode skips cloud
storage and callbacks. Preserve checkpoint files for reconciliation and remove
them only through the existing stopped-worker cleanup. Roll back by disabling
the flag and keeping the checkpoints and job receipts together.

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `VOICE_SAMPLE_PATH` | `/app/voices/default/reference.wav` | Path to reference voice WAV |
| `VOICE_SAMPLE_REF_TEXT` | *(empty)* | Transcription of the reference audio. When set, uses ICL mode (higher-quality cloning). When empty, uses x-vector-only mode (no transcription needed — default). |
| `TTS_LANGUAGE` | `auto` | Language code or automatic selection |
| `SINGLE_SHOT_SEGMENT_WORDS` | *(tier default)* | Words per studio segment — overrides the active tier default (CPU 100 / LOW 80 / MID 70 / HIGH 60); clamped to 30-300 |
| `SINGLE_SHOT_OVERLAP_MS` | `500` | Overlap crossfade in milliseconds |
| `MAX_WORKERS` | `4` | Thread pool size for parallel synthesis (CPU mode) |
| `HARDWARE_TIER` | Auto-detected | Optional tier override: `cpu_only`, `low_vram`, `mid_vram` or `high_vram` |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL for job persistence |
| `REDIS_JOB_TTL` | `86400` | Job retention time in seconds (24 hours) |
| `STORAGE_BACKEND` | `local` | Storage backend: local/gcs/s3 |
| `GCS_BUCKET_NAME` | - | Google Cloud Storage bucket name (if using GCS) |
| `S3_BUCKET_NAME` | - | AWS S3 bucket name (if using S3) |
| `GCS_AUDIO_PREFIX` | `audio/articles` | Storage path prefix for uploads |
| `N8N_CALLBACK_URL` | - | Webhook URL for job completion |
| `MAX_JOB_DURATION_SECONDS` | `28800` | Application job timeout in seconds (minimum 300). After a timeout, reconcile the job ID and worker state before resubmitting. |
| `DRY_RUN_GATE` | `false` | Acoustic quality gate mode. `false` = enforce (reject segments that fail quality checks). `true` = shadow/calibration mode (log failures but pass all segments through). |

### Hardware Tiers

| Tier | VRAM | TTS Model | LLM Model | Output Quality |
|---|---|---|---|---|
| CPU only | None | Qwen3-TTS-12Hz-0.6B-Base | qwen3.5:2b | 192kbps, 48kHz |
| Low (<12 GB) | <12 GB | Qwen3-TTS-12Hz-0.6B-Base | qwen3.5:4b (Ollama) | 192kbps, 48kHz |
| Mid (12–18 GB) | 12–18 GB | Qwen3-TTS-12Hz-1.7B-Base | Qwen/Qwen3.5-4B (vLLM fp8) | 256kbps, 48kHz |
| High (18+ GB) | 18+ GB | Qwen3-TTS-12Hz-1.7B-Base (bf16) | Qwen/Qwen3.5-9B (vLLM fp8, 64K ctx) | 320kbps, 48kHz, −14 LUFS |

### Performance Tuning

#### CPU mode

The application includes parallel chunk synthesis and a `MAX_WORKERS` setting for CPU mode. Qualify a compatible image and measure synthesis wall time and peak host memory at the intended worker count.

#### GPU mode

The maintained service image uses CUDA. Select a GPU with enough measured VRAM and test the image, quality settings and workload on the intended host. See the [quick start](QUICKSTART.md#start-an-isolated-server).

## Redis job persistence

The standalone stack uses Redis with append-only persistence. Job records expire after the configured TTL. On a compatible server, queued jobs with a pinned reference can resume after restart. Processing and paused jobs interrupted by restart can fail. A memory-backed job store lasts for one service process. Check `job_store` and `jobs_count` in `GET /health`, and see the [operations guide](../docs/OPERATIONS.md#storage-and-recovery).

## Performance benchmarks

The November 2026 Founder Reality trial ran a 2,717-word job on one L4 in about 2 hours 10 minutes. A clean image build and model setup consumed about 61 GB in that trial. Best-of-N synthesis, transcript checks and segment recovery make timing sensitive to model, text and quality settings. Measure wall time, VRAM, host RAM, output size and recovery on the selected deployment.

## Troubleshooting

### Model download fails

First run downloads Qwen3-TTS model weights. If it fails:

```bash
# Pre-download inside container
docker exec -it tts-service python -c "import torch; print('OK')"
```

### Out of memory errors

If the service crashes with OOM:
- Set `SINGLE_SHOT_SEGMENT_WORDS=40` to force shorter studio segments
- Increase system swap space
- Use GPU mode if available

### Poor audio quality

- Ensure reference WAV is high quality (no noise, 22 kHz, 15–30s ideal)
- Set `VOICE_SAMPLE_REF_TEXT` to the transcription of your reference audio — enables ICL mode (significantly better voice cloning than x-vector-only)
- Use `HARDWARE_TIER=high_vram` if your GPU supports it — bf16 precision, larger LLM, quality re-synthesis
- Ensure language matches reference voice
- Use `HARDWARE_TIER=mid_vram` or higher — larger TTS model, best-of-3 segment selection, and DeepFilterNet enhancement all improve coherence

### Jobs lost after restart

Check Redis is running: `docker ps | grep redis`
Check health endpoint for `job_store` value (should be `"redis"`)

### Storage upload fails

Check authentication credentials for your configured `STORAGE_BACKEND`.

## Development

### Project Structure

```
tts-service/
├── app/                        # Application package
│   ├── __init__.py            # Package initialization
│   ├── main.py                # FastAPI application entry point
│   ├── config.py              # Configuration and environment variables
│   ├── dependencies.py        # FastAPI dependency injection
│   │
│   ├── api/                   # API layer
│   │   ├── __init__.py
│   │   └── routes/
│   │       ├── __init__.py
│   │       ├── tts.py         # TTS endpoints (generate, status, download)
│   │       ├── voices.py      # Voice profile endpoints (upload, list, delete)
│   │       └── health.py      # Health check endpoints
│   │
│   ├── core/                  # Core functionality
│   │   ├── __init__.py
│   │   ├── exceptions.py      # Custom exception classes
│   │   ├── hardware.py        # Hardware tier detection + EngineConfig
│   │   └── tts_engine.py      # Qwen3-TTS engine wrapper
│   │
│   ├── models/                # Pydantic schemas
│   │   ├── __init__.py
│   │   └── schemas.py         # Request/response models
│   │
│   ├── domains/               # Domain-driven business logic
│   │   ├── __init__.py
│   │   ├── job/               # Job management domain
│   │   │   ├── __init__.py
│   │   │   ├── state.py       # JobState enum and JobStatus dataclass
│   │   │   ├── store.py       # Redis/in-memory job storage
│   │   │   ├── notification.py # Webhook notifications (n8n)
│   │   │   ├── runner.py      # Background job runner entry point
│   │   │   └── tts_job.py     # Complete TTS pipeline orchestration
│   │   ├── narration/         # LLM narration script generation
│   │   │   ├── __init__.py
│   │   │   ├── factory.py     # Strategy factory (selects by hardware tier)
│   │   │   ├── strategy.py    # ChunkedStrategy + SingleShotStrategy
│   │   │   ├── prompt.py      # Tier-specific system prompts
│   │   │   └── validator.py   # NarrationValidator (entity preservation)
│   │   ├── storage/           # Pluggable storage backends
│   │   │   ├── __init__.py    # Factory: get_storage_backend()
│   │   │   ├── local.py       # LocalStorageBackend (local:// URIs)
│   │   │   ├── gcs.py         # GCSStorageBackend (gs:// URIs)
│   │   │   └── s3.py          # S3StorageBackend (s3:// URIs)
│   │   ├── synthesis/         # TTS synthesis orchestration
│   │   │   ├── __init__.py
│   │   │   ├── chunker.py     # Text chunking for synthesis
│   │   │   ├── concatenate.py # Audio concatenation utilities
│   │   │   ├── normalize.py   # Audio normalization
│   │   │   ├── mastering.py   # Audio mastering with fallback
│   │   │   ├── quality.py     # Audio quality validation and mastering wrapper
│   │   │   ├── quality_check.py # Per-chunk quality check and resynthesis
│   │   │   └── service.py     # Synthesis orchestration (sequential/parallel)
│   │   └── voices/            # Voice profile management
│   │       ├── __init__.py
│   │       ├── registry.py    # VoiceRegistry (resolve, list, delete)
│   │       └── upload.py      # Voice sample validation and save
│   │
│   └── utils/                 # Utility functions
│       ├── __init__.py
│       └── text.py            # Text chunking utilities
│
├── voices/                    # Voice samples directory (Docker volume)
│   └── default/
│       └── reference.wav      # Your voice sample (not in git)
│
├── Dockerfile                 # Container image definition
├── requirements.txt           # Python dependencies
├── QUICKSTART.md              # Quick start guide
└── README.md                  # This file
```

### Module Responsibilities

| Module | Description |
|--------|-------------|
| `app/main.py` | FastAPI app initialization, lifecycle management |
| `app/config.py` | Centralized configuration from environment variables |
| `app/core/hardware.py` | Hardware tier detection and EngineConfig singleton |
| `app/core/tts_engine.py` | Thread-safe Qwen3-TTS wrapper with singleton pattern |
| `app/core/exceptions.py` | Domain-specific exception hierarchy |
| `app/domains/job/store.py` | Job persistence with Redis + in-memory fallback |
| `app/domains/synthesis/service.py` | Parallel/sequential chunk synthesis |
| `app/domains/synthesis/concatenate.py` | WAV concatenation with streaming for large files |
| `app/domains/synthesis/normalize.py` | EBU R128 loudness normalization |
| `app/domains/synthesis/mastering.py` | Broadcast mastering chain: compress → two-pass EBU R128 loudnorm → true peak limit |
| `app/domains/narration/strategy.py` | ChunkedStrategy (CPU/LOW) and SingleShotStrategy (MID/HIGH) |
| `app/domains/narration/validator.py` | Entity-level information preservation check |
| `app/domains/storage/` | Pluggable storage: LocalStorageBackend, GCSStorageBackend, S3StorageBackend |
| `app/domains/voices/registry.py` | Voice profile resolution with backward-compat fallback |
| `app/domains/job/notification.py` | Webhook callbacks with retry logic |
| `app/domains/job/tts_job.py` | Complete TTS pipeline orchestration |
| `app/utils/text.py` | Sentence-boundary text chunking |

### Running Tests

```bash
# Install dev dependencies
pip install pytest pytest-asyncio httpx

# Run tests
pytest tests/
```

### Code Style

This project follows PEP 8 conventions enforced by ruff:
- Max line length: 120 characters
- Use type hints for all function signatures
- Follow PEP 8 naming conventions
- Document all public functions with docstrings

## License

Vinci Narrator uses the [repository MIT license](../LICENSE).

## Support

For issues specific to:
- **TTS service**: Open issue in this repository
- **Qwen3-TTS model**: See [Qwen on Hugging Face](https://huggingface.co/Qwen)

## Credits

Built with:
- [Qwen3-TTS](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base) - Voice cloning model
- [FastAPI](https://fastapi.tiangolo.com/) - API framework
- [pydub](https://github.com/jiaaro/pydub) - Audio processing
- [Ollama](https://ollama.com/) - Bundled LLM inference (cpu/low VRAM tiers)
- [vLLM](https://github.com/vllm-project/vllm) - High-throughput LLM serving (mid/high VRAM tiers)
