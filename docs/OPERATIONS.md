# Operating Vinci Narrator

## Install and manage the private stack

Use the [quick start](../tts-service/QUICKSTART.md) on an approved NVIDIA Linux host. The default path builds the existing synthesis image and runs the hardware probe, Redis and the API. The startup check waits for the TTS model and a Redis-backed job store. The check works with an empty voice volume. A compatible server reports model readiness and whether a voice is available at `/health/ready`.

Use the same checkout, standalone environment file and Compose project name each time:

```bash
./install.sh --status
docker compose --env-file .env.standalone -f docker-compose.standalone.yml logs --tail=100 tts-service
./install.sh --stop
./install.sh --restart
```

Drain active jobs and collect completed artifacts before planned restarts. Use `--env-file` on every invocation if you chose a custom file. The installer creates a private environment file on first use and preserves an existing file. Its exit codes are 0 for success, 2 for usage, 3 for preflight or configuration failure, and 4 for a Compose operation failure.

Existing Ghost deployments keep their existing project, `.env` and NVIDIA override. See the [legacy workflow guide](../n8n/SETUP_GUIDE.md) to configure or update those integrations. When a legacy stack and a standalone stack share a host, choose a distinct host port and an approved GPU assignment for each.

## Access and credentials

The standalone API listens on host loopback. Redis has no published port. Docker Engine 28 or newer is required for documented [loopback port isolation](https://docs.docker.com/engine/network/port-publishing/). Use the organization's approved private tunnel or private TLS endpoint. Configure agents with the endpoint and a reference to the bearer secret through the existing secret store. Supply the credential through process injection or a protected key file. Avoid logging request bodies, environment files and expanded Compose configuration.

The current key grants full deployment access, including voice registration and deletion, job operations and artifact downloads. Limit it to operators and agents authorized for that deployment's data. Rotate by updating the key in the protected environment file, coordinating consumers and rerunning the standalone installer. Keep backend health, metrics and documentation within the private route.

## Storage and recovery

| Volume | Contents and retention |
| --- | --- |
| `private_voices` | Authorized references and profiles. Restrict host and Docker access. Delete a one-off profile only when its jobs and retention obligations are settled. |
| `tts_output` | Local audio and synthesis files. Export approved artifacts and record hashes before the job record expires. Follow the deployment's restricted retention policy for remaining files. |
| `redis_data` | Job metadata, source text and other persisted job inputs. Redis persists to disk with AOF. Protect backups as private data. The default job TTL is one day. The TTL controls job records, while output cleanup follows the service version and operator policy. |
| `model_cache` | Downloaded model weights and caches. Keep the volume across server upgrades to avoid cold downloads. |
| `tier_data` | Hardware probe results. Compose refreshes them when the probe runs. |

Never use `docker compose down -v` as part of a routine upgrade. With an earlier backend that clears the output directory at startup, retrieve completed artifacts before any restart. Verify retention on the exact target revision before relying on restart recovery.

Poll the existing job ID after a client timeout or an interrupted connection. On process loss, inspect persisted statuses after readiness returns. The job store may recover queued work. Processing or paused job recovery depends on the server revision and available checkpoints. Review the job's failure and retained evidence before scheduling a retry. Avoid deleting job records or references involved in uncertain or pending work.

On the target, monitor readiness, queue age, failure rate, GPU memory, Redis memory and volume use. The installer selects one GPU and starts one service process. `NARRATOR_MAX_JOB_SECONDS` defaults to 28,800 and `NARRATOR_JOB_TTL_SECONDS` defaults to 86,400. Set a tighter job wall cap for the target and inspect elapsed time independently. Limit admission to approved work and start with one in-flight synthesis per service. The default TTS container memory cap is 12 GiB (`NARRATOR_MEMORY_LIMIT`). Measure host RAM and GPU VRAM on the actual target. Redis has its own memory cap. A bearer key alone does not implement per-user quotas.

## Upgrade and roll back

1. Drain active work, collect evidence and take a restricted snapshot of required private volumes. Record the deployed Git SHA, image tag and Compose project name.
2. Set `NARRATOR_IMAGE` to a revision-specific local tag in the standalone environment file. Install the new revision with the same project name and volume configuration, then verify readiness, authentication and one authorized synthetic request.
3. If needed, stop the candidate and use the previous checkout and known image tag with the same project name. Run `docker compose --env-file PATH -f docker-compose.standalone.yml up --no-build --wait` with the previous tag selected. Confirm that the previous version understands the retained state before reusing it. Export finished artifacts first, and use a reviewed backup restore if rollback crosses a state-format or output-retention boundary.

A new target needs a real CUDA smoke test covering model load, authorized voice upload, verified generation, download, restart and repeat download before serving employee data. Keep Founder Reality publication in the editorial workflow.
