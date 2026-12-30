# V2 hiring agent phased fix plan

The October audit gave the project **37/100**, or roughly **4/10**. Since then, V2 has added an authenticated résumé review route, deterministic scoring and a cache. The December test report records 40 Python tests (36 passing without PostgreSQL, 38 passing with a disposable PostgreSQL 16 database prior to adding the 2 offline Phase 1 cross-entry-point tests) and 50 successful synthetic replay pairs. Phase 1 scoring consistency is verified across the direct service, CLI, web `/run`, and web `/run_sse` entry points, with the independent n8n workflow explicitly excluded from the Phase 1 rollout. The next engineering priority is Phase 2 boundary verification around the rest of the application. The next measurement priority is Phase 3: finishing the live comparison and having people check the evidence. [October scorecard](../AUDIT_REPORT.md#category-scorecard) · [December results](../TEST_REPORT.md)

The shared conversation asks for three project-readiness milestones, the problem each phase solves, a test for completion and the direction of cost. It specifically identifies scoring conflicts, access control, repeated Gemini calls and recovery from failure. The shared page shows two image-upload placeholders. Their contents were unavailable. The milestones below are proposed acceptance criteria. A fresh project score requires a reassessment of the original ten audit categories. Candidate reports use assessed points and coverage on their own scale. [Shared conversation](https://chatgpt.com/share/6b20465b-11e4-83ee-bdaa-69675602e33c)

| Phase | Working target | Status in this checkout | Cost effect to verify |
|---|---|---|---|
| 1 · 4 → 6 | One scoring contract and a reproducible baseline | **Done.** Verified across direct, CLI, and web `/run` & `/run_sse`; downstream summary prompts aligned; independent n8n export excluded from rollout. | Primarily engineering and local test time. |
| 2 · 6 → 8 | Authorized, repeatable reviews with fewer provider calls | Cold and repeat targets passed offline. Broader access controls and hosted recovery remain open. | Fewer Gemini attempts per review. PostgreSQL, OCR and hosting also consume resources. |
| 3 · 8 → 10 | Demonstrated evidence quality, cost and operational readiness | The live comparison stopped during its first case. Human assessment and hosted verification remain open. | Live tests and reviewer time add validation expense. Recurring savings remain unmeasured. |

## Phase 1 · 4 → 6 · Resolve the scoring conflict

**Problem.** If a summary forces a score out of ten, a criterion with missing evidence can look like a failed requirement. Two reports can then imply different outcomes from the same résumé. For example, seven points earned against eight assessed points, with two possible points unassessed, should read **7/8 assessed, 80% coverage**.

**Work.** Use the job owner's approved, versioned rubric for every applicant to that job. Keep line selection in the extractor and leave the points calculation in Python. Check the CLI, web response and any downstream summary against the same fixture. The independent n8n workflow (`adk_hiring_agent_n8n_workflow.json`) still uses standalone Gemini HTTP nodes and is explicitly excluded from the Phase 1 rollout unless its résumé step is connected to the authorized review service. [Evidence and scoring](../review_evidence.py) · [Root agent](../agent.py) · [Sub-agents](../tools_agents.py) · [n8n workflow](../adk_hiring_agent_n8n_workflow.json)

**Completion checklist.**
- [x] Job owner's approved, versioned rubric enforced; line selection isolated in extractor (`RESUME_INSTRUCTION`) and points/coverage calculated in Python (`assess`).
- [x] Downstream summary instructions (`ConversationalHiringOrchestrator` and `VerdictSynthesizer`) preserve assessed points, assessed maximum, and evidence coverage without forcing a `/10` score.
- [x] Same fixture (`synthetic(0)`, rubric version `1`) verified across direct (`review_upload`), CLI (`review_service.main`), web `POST /run`, and web `POST /run_sse`, all producing identical **7/8 assessed, 80% coverage** reports with Docker unscored.
- [x] Invalid extraction outputs (missing criterion, duplicate ID, out-of-bounds line ref) rejected and never stored or retrievable as completed reports; missing rules, ambiguous dates, and negated claims remain unscored for human review.
- [x] Optional GitHub links leave résumé points and coverage unchanged and keep the employment decision with a human reviewer.
- [x] Independent n8n workflow explicitly excluded from the Phase 1 rollout (with `test_n8n_decision.js` passing for its standalone human-review formatter).
- [x] Input fixture, rubric version, and resulting reports saved for each supported entry point. [Verification cases](./FIX_VERIFICATION.md#phase-1--scoring) · [Saved Phase 1 reports](../test_results/phase1-scoring-verification.json)

## Phase 2 · 6 → 8 · Control who can review and how often Gemini runs

**Problem at 6.** Correct arithmetic alone gives no assurance that the caller can see this application, that a repeat upload avoids a billable call, or that an interrupted worker can recover safely.

| Work item | Existing behavior | Remaining fix or verification |
|---|---|---|
| Access | Dedicated review requests are intercepted before ADK writes history. PostgreSQL checks the bearer grant against the reviewer, session, application and job. | Connect grant issuance to the hiring system's authenticated user. Protect general ADK chat and administration routes. If n8n is enabled, authenticate its webhook separately. Verify cross-organization denial and revocation on a cache hit. |
| Prompt injection | A résumé or OCR line can contain instructions aimed at the reviewer. The direct extractor receives numbered lines and approved criteria in a fresh request without tools. Python controls points. | Verify that each approved provider preserves this boundary. Check job-description drafts before rubric approval and test any enabled GitHub or n8n path separately. [Prompt-injection checks](./FIX_VERIFICATION.md#prompt-injection) |
| Duplicate work | A versioned key covers the original file digest, application, job, rubric and processing configuration. An atomic database claim gives one worker ownership. | Confirm the staged client uses the direct route for both new and repeated uploads. Trace one successful cold request, a zero-request hit and a pending simultaneous upload. |
| Failure recovery | Expiring leases, guarded writes and a parsing checkpoint support retries. Only explicitly approved résumé providers can receive a fallback request. | Exercise worker loss, provider unavailability, invalid evidence and deletion during a review. Verify a stale worker cannot publish and the ledger includes failed attempts. |

**Completion test.** Demonstrate an authorized cold review and repeat, a denied read with zero provider calls, and recovery after an interrupted review. Record provider attempts by endpoint, including fallbacks. The 50-case offline replay already established **150 original vs. 50 new cold attempts and zero repeat attempts**. This is a 66.7% reduction in simulated cold requests. Live prices, output volume and cache-hit frequency determine monetary savings. [Direct route](../review_web.py) · [Database claims](../review_store.py) · [Recovery and access tests](../tests/test_review.py)

## Phase 3 · 8 → 10 · Establish quality, cost and release readiness

**Problem at 8.** A line ID can be valid while the cited text fails to support the claim. An exact approved anchor can also miss a legitimate paraphrase. Mock responses cannot establish either real-world accuracy or billed cost.

1. **Benchmark the approved model.** Resume the saved comparison on the same 50 synthetic documents and approved rubric. Include the earlier attempts in the totals. Keep baseline, cold and repeat results separate. The recorded 503/504 failures and missing usage leave the live comparison open. [Benchmark and resume behavior](../tests/benchmark_resume.py)
2. **Have reviewers check the excerpts.** Agree on acceptable unsupported-claim and missed-evidence rates before looking at the results. Review both versions against the source documents, including scans, two-column layouts, negation, ambiguous dates and keyword lists. Examine disagreements and coverage by document type. Compare paired synthetic résumés to see whether instruction-like text changes which genuine evidence the model cites or omits. Evaluate a smaller model only after establishing this baseline. [Quality and cost worksheet](./FIX_VERIFICATION.md#phase-3--quality-cost-and-release)
3. **Verify the deployment.** On the intended host, exercise authentication, a scanned upload, database recovery, retention and deletion. Check logs for candidate text and credentials. Test rollback to the last approved configuration and a manual review path during provider outages. Record the build, configuration versions, test results and unresolved risks. The Render blueprint uses a native Python build, so verify OCR language data on that host even if the container test passes. [Render configuration](../render.yaml) · [Container configuration](../Dockerfile)

**Completion test.** The release owner can produce a complete paired benchmark, a human-reviewed quality report, a reconciled cost comparison or free-tier usage comparison, and a successful staging and rollback record. Re-score the ten audit categories with links to that evidence. Any category still missing evidence remains open. A hiring team member owns each employment decision.
