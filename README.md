# Vinci Narrator

Vinci Narrator is an open-source, agent-friendly speech generation service. Provide an authorized voice recording and text, and receive an audio file using infrastructure you control.

Built by SimpleDirect for employees, developers and coding agents. The API and CLI submit speech jobs, track progress and retrieve private MP3s. The existing Qwen3-TTS synthesis engine runs on your server. Your host, storage, and networking can still incur costs.

## Start the service

On an amd64 Linux Docker host with an NVIDIA GPU and NVIDIA Container Toolkit:

```bash
git clone https://github.com/getsimpledirect/ghost-narrator.git
cd ghost-narrator
./install.sh --standalone
```

The installer creates local credentials and starts TTS and Redis. It keeps the model cache, voice references and audio in local volumes and binds the API to loopback. Add an authorized voice after setup. The [quick start](tts-service/QUICKSTART.md) covers server prerequisites, health checks and the first download.

## Generate an MP3

The lightweight client requires Python 3.10 or newer. For a client on the server, export the bearer key from the generated standalone configuration before submitting a job.

```bash
python -m pip install ./cli
export VINCI_NARRATOR_API_KEY="$(sed -n 's/^NARRATOR_TTS_API_KEY=//p' .env.standalone)"
vinci-narrator health --json
vinci-narrator voices add george --sample authorized-reference.wav
vinci-narrator generate --voice george --input approved.txt \
  --output approved.mp3 --require-verification --json
```

These commands use the named-voice and artifact-evidence API. A remote client needs the authorized endpoint and bearer key. See the [CLI reference](cli/README.md) for private connections, earlier server revisions and async recovery. For direct HTTP clients, use the [API reference](tts-service/README.md#api-endpoints) or the server's `/openapi.json`.

The CLI submits exact text and asks for transcript verification on compatible servers. For Founder Reality, use the approved narration-ready text verbatim and keep audio review and publication in the editorial workflow.

## Run and maintain

- [Operations guide](docs/OPERATIONS.md) covers private access, upgrades, retention and recovery.
- [Ghost and n8n integration](n8n/SETUP_GUIDE.md) documents the optional publishing workflows. Use `./install.sh --legacy` to configure that stack. Review where article text, reference recordings, and audio go when you enable an external LLM, cloud storage, or Ghost publishing.
- [Security policy](SECURITY.md) covers deployment boundaries and vulnerability reporting. [Agent instructions](AGENTS.md) cover routine operation and engineering.

The maintained service image uses CUDA on amd64 Linux. The application has CPU code paths. Native macOS and Apple Silicon server operation require separate qualification. In the repository's November 2026 trial, one 2,717-word job took about 2 hours 10 minutes on an L4. Estimate long jobs from measurements on your actual hardware, model and quality settings. See the [service benchmarks](tts-service/README.md#performance-benchmarks).

Vinci Narrator retains the [MIT license](LICENSE) and [original attribution](NOTICE). Keep the required notices, check the terms of each model artifact and dependency, and obtain permission for the voice recordings and source text you use.
