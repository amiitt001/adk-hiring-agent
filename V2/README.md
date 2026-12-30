# V2 — Audited ADK Hiring Agent

V2 is the actively maintained implementation. It is isolated from the preserved V1 source snapshot. This is decision-support software; it must not make or trigger final employment decisions.

The [phased fix plan](./docs/PHASED_FIX_PLAN.md) tracks the 4 → 6 → 8 → 10 project-readiness targets, remaining work and tests for each phase.

## Setup

Requires Python 3.10+, a Gemini API key, and optionally a GitHub token. The token is required to retrieve GitHub's public contribution breakdown; without it, profile verification and the public repository count still work, while contribution details are reported as unavailable.

```bash
python3 -m venv venv
. venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Set `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) in `.env` for the Gemini Developer API, **or** configure Vertex AI ADC (`GOOGLE_GENAI_USE_VERTEXAI=true`, `GOOGLE_CLOUD_PROJECT=<project-id>`, `GOOGLE_CLOUD_LOCATION=global`, and `GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json` for external servers). When using Vertex AI ADC, remove or unset `GEMINI_API_KEY` and `GOOGLE_API_KEY` so the SDK does not prioritize an API key over ADC (`settings.py` and `start.sh` also unset them when `GOOGLE_GENAI_USE_VERTEXAI` is enabled). Set `MODEL_NAME` to a supported Gemini model if you want to override the default. Never commit `.env` or real credentials.

## Automatic API fallback

Keep the primary Gemini key in `GEMINI_API_KEY`. Optionally configure additional Gemini keys and LiteLLM provider/model names in `.env`:

```dotenv
GEMINI_FALLBACK_KEYS=second_gemini_key,third_gemini_key
MODEL_FALLBACKS=openai/gpt-4.1-mini
OPENAI_API_KEY=your_openai_key
MODEL_TIMEOUT_SECONDS=30
```

Each general chat model call tries the primary Gemini key, additional Gemini keys in order, and then the configured LiteLLM models. Use providers that support tool calls and configure their credentials. General chat fallbacks receive the job description and general chat history. Submit candidate documents through a dedicated review session.

The agent tries the next configured key or model when Gemini returns HTTP 400 with `API_KEY_INVALID`. Other HTTP 400 errors surface immediately. Fallback also applies to connection failures, HTTP 408, 429, 5xx, or a first-response timeout. Once a response starts streaming, interruptions are reported to avoid replaying tool calls. The routing applies to V2 web and CLI agents. The independent n8n export uses its own HTTP nodes.

## Run

```bash
./run.sh web       # Authenticated hiring review server at http://127.0.0.1:8080
./run.sh dev       # Private local ADK Dev UI at http://127.0.0.1:8080
./run.sh cli       # ADK command-line interface
./run.sh launcher  # local-only API-key setup UI at http://localhost:8888
```

For the production-style container/Render entry point, `start.sh` requires the API key in the process environment and defaults `HOST` to `127.0.0.1` (override `HOST=0.0.0.0` in container platforms like `Dockerfile`). It serves `review_web:app`, which exposes only the authenticated `POST /run` and `POST /run_sse` résumé review routes and keeps the ADK development UI, session management, ordinary chat, and administration routes off the shared server. The launcher and `dev_web.py` are strictly loopback-only (`127.0.0.1`, `localhost`, `::1`).

## Authorized résumé reviews

The hiring system provisions an authenticated review session for each application. A client sends its opaque bearer token, user ID and assigned `review-...` session ID to `/run` or `/run_sse`. Completed reviews return HTTP `200` with an ADK-compatible event (`X-Review-Status: completed` and `actions.stateDelta`). Non-completed outcomes return structured JSON (`{"status": ..., "cached": ..., "message": ...}`) with HTTP `202` (`pending`), `401`/`403` (`denied`), `422` (`human_review`), or `503` (`unavailable`). Review inputs and reports stay out of ordinary ADK chat history.

For CLI uploads, `review_service.py` prints the human-readable message and exits with `0` (`completed`), `1` (`denied`), `2` (`pending`), `3` (`human_review`), or `4` (`unavailable`).

1. Install the SQL in `sql/resume_reviews.sql` in a private PostgreSQL database and set `REVIEW_DATABASE_URL`. The worker needs to read and lock job, application and grant rows and maintain `review_results`.
2. The job owner approves a versioned JSON array in `review_jobs.approved_criteria` and sets the retention period in seconds. RubricBuilder can draft criteria. Approval is a hiring-system operation. An absent approved version pauses the upload.
3. Link each application to its organization and job. After the hiring system authenticates the reviewer and verifies their application and job permissions, issue a random bearer token (at least 32 random bytes). Store its lowercase SHA-256 hex digest, reviewer ID, assigned session ID, organization, application, job and expiry in `review_grants`. Deliver the token over the authenticated channel. Revocation deletes the grant. Issue a separate grant for each authorized reviewer.
4. Set `RESUME_APPROVED_MODELS` to an ordered list of explicitly approved endpoints, for example `gemini-3.5-flash`. Supported entries are Gemini Developer API model names and `openai/<model>` on the OpenAI API. Credentials come from the primary Gemini key or `OPENAI_API_KEY`. Review calls use one attempt per listed endpoint. Chat fallbacks and backup Gemini keys are configured separately.
5. Install English Tesseract language data for scans and set `TESSDATA_PREFIX` to the directory containing `eng.traineddata`. The V2 container includes this data. A scan requiring unavailable OCR goes to human review.

For a local file, use the same authorized service from the CLI. The command prompts for the token or reads `REVIEW_ACCESS_TOKEN`.

```bash
./run.sh review "$REVIEW_USER_ID" "$REVIEW_SESSION_ID" candidate.pdf
```

For a web client, send the normal ADK run envelope with an Authorization bearer header. Replace the example identities with those provisioned for the logged-in reviewer. For a PDF, use a single `inlineData` part containing `mimeType: "application/pdf"` and the base64-encoded original bytes.

```json
{"appName":"hiring_agent","userId":"reviewer","sessionId":"review-example",
 "newMessage":{"role":"user","parts":[{"text":"Implemented a REST API for inventory tracking."}]}}
```

A criterion uses job-specific approved anchors and points rules. An example worth eight possible points is shown below.

```json
[{"criterion_id":"api","description":"Hands-on inventory REST API implementation","max_points":8,
  "anchors":{"implemented":["Implemented a REST API for inventory tracking."]},
  "points":{"implemented":7}}]
```

The extractor returns a label and original line references for each criterion. Python resolves the references, checks cited lines against complete approved examples and checks adjacent context for qualifiers. Novel descriptions and disputed claims require human interpretation. Missing rules and unknown evidence leave a criterion unscored. Coverage is the assessed maximum divided by all possible points. Profiles and repository links are optional and excluded from the model input.

Completed reviews are keyed by organization, application, job/version, rubric/version, original SHA-256, parser, prompt, model configuration and scoring policy. Concurrent clients can receive a pending result and repeat the upload. A lease heartbeat and owner-guarded updates prevent stale workers from publishing. A validated, contact-reduced parsing checkpoint survives a failed model call until expiry and is removed on completion. The policy covers excerpts in reports as well as checkpoints. Deleting an application cascades to grants and results. On individual file deletion the hiring system must delete its `review_results` rows by organization, application and file digest. The web worker purges expired rows every minute. For CLI-only installations, schedule `DELETE FROM review_results WHERE expires_at <= now()` using the retention policy. Configure the same policy for database backups.

## Measuring request counts and cost

Run tests against a disposable PostgreSQL database by setting `REVIEW_TEST_DSN`. Each run creates and drops its own schema. The replay uses 50 generated résumés, including scans, two-column PDFs, ambiguous dates, negations, missing skills and keyword stuffing. It measures the original ADK orchestration against the direct service with a pre-approved rubric. The original receives the same synthetic source as text because its résumé input expects text.

```bash
python tests/benchmark_resume.py --baseline-v2 /path/to/original/V2 --output replay.jsonl
python tests/summarize_review_benchmark.py replay.jsonl
```

The default replay mocks both model transports. For an authorized synthetic live benchmark, add `--live` and use a separate output file. Add `--resume` to continue a saved ledger with the same inputs and model. The ledger includes every recorded attempt from earlier runs. Keep this synthetic evaluation ledger separate from production telemetry. Have human reviewers compare the excerpts, unsupported claims and coverage against the source for each case before changing models.

Pass `--billing rates.json` to the summarizer for live results. Supply the actual provider rates in a common currency per million tokens, allocated hosting charges for each flow, cost per OCR page and any invoice-reconciled charge for attempts with missing usage. The JSON keys are `per_million[model].{input,cached_input,output}`, `hosting.{original,cold,repeat}`, `ocr_per_page` and `unmetered_charge.{original,cold,repeat}`. Gemini output includes reasoning tokens. Cached tokens are subtracted from ordinary input before pricing. Use rates applicable to the workload's tier and context length. The summarizer reports savings for 50 completed paired cases with a positive baseline cost. For a free tier, compare request and token counts.

## Tests

With dependencies installed, run:

```bash
python -m unittest discover -s tests -v
node tests/test_n8n_decision.js
```

These tests use mocked GitHub responses and do not require Gemini credentials. See [TEST_REPORT.md](./TEST_REPORT.md) for tested scope and gaps.

## V2 architecture and limitations

- Root agent and agent tools are defined in `agent.py` and `tools_agents.py`.
- `adk_agents/hiring_agent/` provides the ADK Web app discovery wrapper.
- GitHub validation reports the public repository count and, when `GITHUB_TOKEN` is configured, a one-year public contribution summary grouped by repository (commits, pull requests, issues, and reviews). It identifies the most active repository by combined event count and by commit count. It does not inspect source code or establish authorship or skill.
- The direct résumé route supports PDF and UTF-8 plain text. The independent n8n export has its own workflow and model calls and is excluded from the Phase 1 rollout until connected to the authorized review service.

See the [audit report](./AUDIT_REPORT.md), [security audit](./SECURITY_AUDIT.md), [architecture review](./ARCHITECTURE_REVIEW.md), [remediation report](./REMEDIATION_REPORT.md), and [deployment readiness review](./DEPLOYMENT_READINESS.md).
