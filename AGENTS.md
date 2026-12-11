# Vinci Narrator

Vinci Narrator is SimpleDirect's internal-first, open-source speech service. Use authorized voice recordings and approved text to produce private MP3s. The API and CLI are the primary interfaces.

## Repository and ownership

- `install.sh`, `docker-compose.standalone.yml` and `.env.standalone.example` configure the standalone stack. The legacy Ghost setup lives in `scripts/install-ghost.sh`, `docker-compose.yml`, `docker-compose.gpu.yml`, and `n8n/`.
- `cli/` packages the HTTP client independently. `tts-service/app/` owns synthesis, job state, voices and the API. Follow the target server's OpenAPI contract and coordinate backend changes with the engine owner. Use an isolated worktree when another lane is active.
- [Quick start](tts-service/QUICKSTART.md) covers the supported runtime, setup and first MP3. [Service/API reference](tts-service/README.md) covers the HTTP API and service tests. [Operations](docs/OPERATIONS.md) covers deployment, retention and recovery.

## Agent workflow

1. Obtain the authorized endpoint and credential reference from the deployment owner. Configure `VINCI_NARRATOR_URL` and inject `VINCI_NARRATOR_API_KEY` into the process. Start a new standalone service with `./install.sh --standalone` on the qualified NVIDIA Linux host. Use `vinci-narrator health --json` to check model readiness. Use standalone service status to check Redis and the rest of the stack.
2. Choose an authorized named voice from `vinci-narrator voices list --json`. Use `default` after the operator confirms a default recording is installed. Use `voices add NAME --sample reference.wav` for a new named profile or `generate --voice-sample reference.wav` for a recording used by one job. The service removes its temporary WAV after the job is terminal. If submission is uncertain, keep the job ID and ask the authorized operator to reconcile the upload.
3. Submit approved UTF-8 prose with `generate --voice NAME --input approved.txt --async --job-id STABLE_ID --require-verification --json`. Derive the stable ID from an approved revision and a voice/version ID. On uncertain submission, query `jobs status STABLE_ID --json` before deciding whether to resubmit the same request. Treat an async receipt as acceptance.
4. Wait within the assigned budget with `jobs wait STABLE_ID --timeout SECONDS --require-verification --json`. Then use `jobs download STABLE_ID --output approved.mp3 --require-verification --json`. Check the terminal status, transcript verification and checksum match. Record job ID, input digest, voice reference ID and artifact checksum without copying source text or credentials into logs.
5. On timeout, recover by polling the same job ID. Investigate failed verification, service readiness or expired job records before launching any new synthesis. Keep failed or cancelled jobs and any available evidence under the service's retention policy. For Founder Reality, read the approved narration-ready wording verbatim, including all sections. Leave editing, approval and publishing in the existing editorial workflow.

## Tests and authority

Install the client with `python -m pip install ./cli`. Run `python -m pytest -q tests` for installer and mock HTTP tests with pytest and httpx available. Use the engine's documented test suite for API changes. Validate Compose with synthetic data and an isolated project. Use live GPU synthesis only on an authorized host within its job, compute and data budgets.

An implementation assignment authorizes routine local edits and tests in its scope. Deployment, spend, network changes, access grants, transfer or deletion of private recordings and artifacts, and any publication each require their own authority. Use existing authorized access and credentials. Private service credentials grant access to the whole deployment. Keep them in the approved secret store and keep article text and reference audio out of logs and version control.
