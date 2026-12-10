# Security Policy

## Supported Versions

We currently support the following versions of Vinci Narrator:

| Version | Supported          |
| ------- | ------------------ |
| Latest  | :white_check_mark: |
| < 1.0   | :x:                |

*The current release is v2.0.0 - see [releases](https://github.com/getsimpledirect/ghost-narrator/releases) for details.*

## Reporting a Vulnerability

If you discover a security vulnerability within Vinci Narrator, please report it via **GitHub Issues**: https://github.com/getsimpledirect/ghost-narrator/issues

Please mark the issue as "Security" or email the maintainer directly if it's sensitive.

Please include the following information:

- **Type** of vulnerability (e.g., XSS, SQL injection, etc.)
- **Full paths** of source file(s) related to the vulnerability
- **Location** of the affected source code (tag/branch/commit or direct URL)
- **Any** special configuration required to reproduce the issue
- **Step-by-step** instructions to reproduce the issue
- **Proof-of-concept** or exploit code (if possible)
- **Impact** of the issue, including how an attacker might exploit it

## What to Expect

- **Acknowledgment**: You should receive a response within 24 hours
- **Status Update**: We will provide updates on the progress of fixing the vulnerability
- **Disclosure**: Once the vulnerability is fixed, we will publicly disclose the vulnerability details

## Security Best Practices

The standalone Compose file publishes only the API on loopback. Redis is password protected and has no host port. Use Docker Engine 28 or newer for loopback isolation. Extend remote access through an authorized tunnel or private TLS endpoint. Bearer keys grant access to all voices, jobs and artifacts in the deployment. Keep the credential file, Docker access, volumes and backups restricted to authorized operators.

When deploying Vinci Narrator:

1. **Never commit secrets** - Use `.env.example` as a template, never commit `.env`
2. **Rotate credentials regularly** - Especially n8n encryption keys and API keys
3. **Use HTTPS** - Enable TLS/SSL for all web-facing services
4. **Restrict network access** - Use firewall rules to limit access to internal services
5. **Keep dependencies updated** - Use Dependabot to receive security updates
6. **Monitor logs** - Review Docker and application logs for suspicious activity

## Automation readiness

Treat the bundled n8n workflows as templates, not as an authorization to expose them publicly. The current static-content webhook and TTS callback workflow do not establish request authentication themselves. The Ghost webhook verifier also permits requests when `N8N_GHOST_WEBHOOK_SECRET` is unset. Keep automatic publish/backfill disabled until all of the following are implemented and exercised:

- fail-closed authentication for every inbound trigger and callback;
- deterministic, revision-bound job IDs and duplicate suppression on retry;
- rejection of callbacks for an older article revision or superseded job;
- explicit publication/status/tag exclusions;
- verification that the final storage object exists, is non-empty and is playable before a job is called complete;
- fail-closed transcript validation for source-preserving narration, including a second ASR check after any retry;
- least-privilege storage and Ghost credentials, private TTS/Redis ports, TLS and log redaction.

Starting paid compute, changing firewall/security settings, uploading a personal voice sample, writing to Ghost and enabling automation are separate approvals. A one-article preview should use local storage on an ephemeral worker and should not start n8n.

## Architecture Security Model

Vinci Narrator uses a **defense-in-depth** approach with multiple security layers:

### Layer 1: Docker Network Isolation
The legacy Ghost stack in `docker-compose.yml` uses `pipeline_net` and publishes integration ports:

- **TTS Service** (`tts-service`) - Port 8020 published to host for direct API access; protected by API key auth (see Layer 3)
- **n8n** (`n8n`) - Port 5678 published for webhook receiving and UI access
- **Redis** (`redis`) - Port NOT published; accessible only within `pipeline_net`
- **Ollama** (`ollama`) - Port 11434 published for local LLM access

### Layer 2: VM Firewall
For production deployments, restrict access at the firewall level:
- Allow inbound to n8n (port 5678) only from Ghost CMS IPs
- Allow inbound to TTS service (port 8020) only from trusted IPs or keep internal
- Block all other inbound access

### Layer 3: TTS Service API Key Authentication
The TTS service requires an `Authorization: Bearer <TTS_API_KEY>` header on all synthesis requests. The standalone installer writes `NARRATOR_TTS_API_KEY` to `.env.standalone`. The legacy installer writes `TTS_API_KEY` to `.env`. The n8n workflow is pre-configured to read it from `$env.TTS_API_KEY` and send it with every request.

To rotate the key: generate a new value (`openssl rand -hex 32`), update `TTS_API_KEY` in `.env`, and recreate services with `docker compose up -d`. For standalone, update `NARRATOR_TTS_API_KEY` in the selected standalone environment file and run `./install.sh` with that same file.

### Layer 4: Ghost Webhook Signature Verification
Incoming Ghost webhooks are verified using HMAC-SHA256 with `N8N_GHOST_WEBHOOK_SECRET`. `./install.sh --legacy` generates this secret. Set the same value in Ghost Admin → Settings → Integrations → Webhooks.

### Layer 5: n8n Authentication
Users access the pipeline through n8n's built-in owner account authentication, not directly to the TTS service.

## Scope

This security policy applies to:
- The Vinci Narrator codebase
- The TTS Service (Qwen3-TTS integration)
- n8n workflows
- Shell scripts and Docker configurations

This policy does NOT apply to:
- Third-party services (Ollama, n8n) - see their respective security policies
- External dependencies (Qwen3-TTS, PyTorch, etc.) - report to upstream maintainers
