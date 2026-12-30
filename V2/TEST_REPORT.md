# Test and Validation Report

## Résumé review verification, 16 December 2026

All **49 Python tests passed (`0` skipped)** using `V2/venv` with `REVIEW_TEST_DSN` pointing to a local PostgreSQL 16 database (note: a separate `V2/.venv` in this checkout lacks required dependencies; `run.sh` creates and uses `V2/venv`). The suite verified `PostgresTests` (revoked-grant zero-report cache-hit checks, simultaneous claims, lease takeover, expiry, deletion, version invalidation, and resumption after malformed evidence), `WebRoutingTests` (shared-host route isolation, `ReviewOutcome` HTTP/CLI status mapping, and static `Dockerfile`/`.dockerignore` exclusion checks), `ProviderTests` (Vertex AI ADC configuration and rate-limit fallback), `RubricBuilderRegressionTests` (schema validation, proficiency alignment, and Markdown-rewrite prevention), `ChatGreetingTests` (loopback `dev_web.app` `"hi"` shortcut and static chat instructions), `Phase1ScoringTests`, `BillingTests`, `EvidenceTests`, `ModelFallbackTests`, `LauncherTests`, `GitHubValidationTests`, and `ADKLoadingTests`. The n8n JavaScript regression check (`node tests/test_n8n_decision.js`) also passed.

Live smoke checks against local Vertex AI (`GOOGLE_GENAI_USE_VERTEXAI=true`, `GOOGLE_CLOUD_LOCATION=global`, `MODEL_NAME=gemini-3.5-flash`) and `review_web:app` passed:
- CLI `./run.sh review` extracted page/line references and GitHub links from a PDF résumé via Vertex AI and cached the result in PostgreSQL.
- `GET /dev-ui/` and `GET /list-apps` returned `404 Not Found`; `POST /run` without a Bearer token returned `401 Unauthorized`; `POST /run` for `ordinary-chat` with a Bearer token returned `403 Forbidden`.
- `POST /run` and `POST /run_sse` on an authorized `review-app-1` session returned HTTP `200` (`X-Review-Status: completed`) with the report.

Remaining out-of-scope checks before production deployment: running `docker build` on a Docker host to verify the built image contains no local `.db`, `.env`, `.venv`, or `test_results` artifacts, and completing a full 50-case `--live` paired benchmark with human accuracy review. Local `test_results/` files referenced below are gitignored. [Phase 1 verification artifact](./test_results/phase1-scoring-verification.json)

The offline comparison used the original V2 agent from commit `290f56e`, the same approved criteria and 50 synthetic documents. Both model transports returned fixture responses. The new flow parsed seven scans with English OCR. All 50 cold reports matched the expected synthetic point totals and all 50 authorized repeats returned the same report.

| Résumé stage | Completed cases | Simulated provider attempts | Median local latency |
|---|---:|---:|---:|
| Original ADK flow | 50 | 150 | 12 ms |
| New cold review | 50 | 50 | 40.5 ms |
| Authorized repeat | 50 | 0 | 13.5 ms |

The 66.7% reduction measures cold request count in this replay. Model generation latency, evidence accuracy against human ratings and monetary savings require live paired results. [Synthetic replay ledger](./test_results/resume-offline-50.jsonl)

The live comparison used only the approved primary `gemini-3.5-flash`. Repeated provider errors, including HTTP 503 and 504, interrupted the first paired case. Across resumed benchmark submissions, the original path attempted five provider requests and the new path attempted two. Two original-path responses reported 7,094 input and 1,250 billable output tokens in total. Usage for the other five attempts is unknown. Four separate diagnostic generation attempts also ended without usage metadata. No human accuracy rating or operating-cost estimate is available. [Partial live ledger](./test_results/resume-live-partial.jsonl)

## October audit

**Audit date:** 2026-10-31
**Environment:** Python 3.12.3, temporary virtual environment, `google-adk` 1.39.1. Tests use mocked GitHub responses; no Gemini credentials or live API calls are needed.

## Results

| Check | Result | Notes |
|---|---|---|
| `python -m unittest discover -s tests -v` | **PASS — 16 tests** | ADK app discovery (1), GitHub REST/GraphQL validation/error cases (12), launcher secret/config cases (3). |
| `node tests/test_n8n_decision.js` | **PASS** | Embedded Code-node syntax and response behavior, missing inputs, and credential handling. |
| `python3 -m compileall -q .` | **PASS** | Python files compile. |
| `bash -n run.sh start.sh` | **PASS** | Shell syntax. |
| JSON parse of n8n workflow | **PASS** | Workflow file is valid JSON. |
| `python -m pip check` | **PASS** | No broken installed requirements in the temporary environment. |
| `git diff --check` | **PASS** | No whitespace errors in tracked changes. |
| `pip-audit -r requirements.txt` | **NOT COMPLETED** | PyPI and OSV advisory service requests timed out, including an escalated retry. Vulnerability status remains unknown. |
| Ruff / Pyright | **NOT RUN** | Tools are not installed; no network-dependent setup was attempted. |
| Live Gemini tests | **NOT RUN** | No credentials were used; the normal suite is offline/mocked. |
| Live ADK server, browser E2E, Docker build, Render deploy | **NOT RUN** | Runtime app discovery was validated, but socket binding, image build, and hosted deployment were outside this validation. |

## Coverage and limits

Unit coverage focuses on GitHub input and mocked REST/GraphQL success/failure handling, launcher handling of secrets, ADK agent discovery, and n8n output formatting. There are no dedicated tests for model output schemas, rubric scoring consistency, orchestration/session isolation, full candidate evaluation, accessibility, authenticated access, or real service retry behavior. The workflow JavaScript test does not prove n8n deployment compatibility or webhook security.

The Python suite is run using `google-adk` 1.39.1 and the project's declared dependencies. Test doubles cover GitHub requests; no external API is contacted. Passing these checks does not establish hiring validity, security against adversarial resumes, or production readiness.
