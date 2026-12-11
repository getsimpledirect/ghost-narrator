# Vinci Narrator CLI

Install from this checkout with `python -m pip install ./cli`. The package requires Python 3.10+ and HTTPX. It talks to the server over HTTP and installs no synthesis dependencies.

## Connection

- `VINCI_NARRATOR_URL` defaults to `http://127.0.0.1:8020`. Use `--endpoint` to override it per invocation. Private HTTPS or loopback HTTP are supported.
- Inject the deployment's bearer key through `VINCI_NARRATOR_API_KEY` or use `--api-key-file /path/to/key` with a protected file containing the key on one line. An explicit file takes precedence. Health uses the model readiness endpoint and sends no key. Standalone Compose also checks Redis.
- Over an authorized SSH connection, use `ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18020:127.0.0.1:8020 USER@HOST` and set `VINCI_NARRATOR_URL=http://127.0.0.1:18020`. Obtain the approved host identity, route and key from the service owner.
- `--request-timeout SECONDS` defaults to 30 per attempt, including the response body. Status and other read-only JSON requests retry at most twice on transient failures. Mutations and artifact streams make one attempt. Use `jobs status` after an uncertain submission and `jobs download` after a failed download.

## Commands

```bash
vinci-narrator health --json
vinci-narrator voices add george --sample reference.wav --json
vinci-narrator voices list --json
vinci-narrator generate --voice george --text "Welcome to Founder Reality." --output welcome.mp3
vinci-narrator generate --voice-sample reference.wav --stdin --output welcome.mp3 < approved.txt
vinci-narrator generate --voice george --input approved.txt --async --job-id essay-rev42-voice3 --require-verification --json
vinci-narrator jobs status essay-rev42-voice3 --json
vinci-narrator jobs wait essay-rev42-voice3 --timeout 3600 --require-verification --json
vinci-narrator jobs download essay-rev42-voice3 --output article.mp3 --require-verification --json
# If the job is still active and cancellation is authorized:
vinci-narrator jobs cancel essay-rev42-voice3 --json
```

Use exactly one text source. Text files and stdin must be UTF-8. Use `--output` for blocking synthesis and `--async` for a receipt. The polling window defaults to 3,600 seconds with checks every three seconds. A timeout leaves the job ID available for recovery. To resume after an uncertain response, look up the same job ID before resubmitting. Use the same approved input and voice version for that ID. A different revision needs a new ID.

For a one-off WAV, `--voice-sample` uses a create-only upload tied to a generated job ID. The service removes its reference when that job finishes, fails or is cancelled, including for async submissions. The service keeps the WAV while the job is active or submission is uncertain. Check the job ID from the receipt or diagnostic before retrying. An authorized operator can reconcile an uncertain upload or an empty directory left by interrupted cleanup on the private voice volume after checking job state and retention requirements. Earlier server revisions without one-job uploads require a registered voice. Use a registered voice for stable job IDs and repeat use.

## Results and failures

JSON mode writes one object to stdout. Diagnostics and progress go to stderr. An async receipt includes `accepted: true` and a job ID. By default, blocking generation, `jobs wait` and `jobs download` require passed transcript verification and artifact evidence. Use the input digest and voice reference ID in the completed status to match the approved revision and authorized recording. A verified download returns the verification verdict, the output path and the matched artifact size and SHA-256. Files are written atomically to new paths. A mismatched download leaves the destination untouched. Use `--allow-unverified` explicitly when the run can proceed without this evidence. Downloads still check any checksum the server supplies.

| Exit | Meaning |
| --- | --- |
| 0 | The requested operation succeeded. An async receipt means the service accepted the job. |
| 2 | Invalid arguments, input or endpoint configuration. |
| 3 | Missing or rejected API credential. |
| 4 | The service was unavailable, unready or rejected the operation. In JSON mode, check `http_status` when present. |
| 5 | Request or polling timeout. Check the job ID before retrying synthesis. |
| 6 | The job failed, was cancelled or has yet to complete when download was requested. |
| 7 | Required verification or artifact integrity failed. |
| 8 | The server lacks the requested capability or returned an invalid response. |
| 9 | The destination already exists or cannot be written. |
| 130 | Interrupted. Recover using the job ID if a request was submitted. |

## Earlier server revisions

The earlier API has exact-text mode and can download local MP3s generated with an operator-installed default reference WAV. It accepts a named-voice field without using it during synthesis. The CLI allows `generate --voice default --allow-unverified` with an automatically assigned job ID on that API. It reports unavailable verification evidence and refuses named or temporary voice generation. Older servers also lack safe non-destructive job cancellation and clear local output on restart. Download completed work before restarting them.

Cancellation uses the advertised cancel-only operation. It retains the job record and refuses cancellation of a completed job.

Earlier API upload supports named profile registration for future use. It lacks atomic create-only semantics. Use a single writer per profile name and check the profile list before registration. The CLI refuses known names. The CLI downloads local artifacts through the authenticated API. Legacy cloud output stays in the legacy workflow.
