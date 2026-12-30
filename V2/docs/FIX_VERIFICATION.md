# Verification and cost worksheet

Use this with the [phased fix plan](./PHASED_FIX_PLAN.md). Record the build commit, rubric and policy versions, model configuration, fixture IDs and environment alongside each result. Keep real applicant excerpts and access tokens out of test logs.

## Phase 1 · Scoring

| Input or change | Expected result | Status |
|---|---|---|
| Confirmed API implementation earns 7 of 8 points. Docker carries 2 possible points and has no evidence. | Every supported report shows **7/8 assessed, 80% coverage**. | Verified across direct, CLI, `/run`, and `/run_sse` ([saved reports](../test_results/phase1-scoring-verification.json), `Phase1ScoringTests`). |
| A required criterion is missing, an ID is duplicated or a reference points outside the document. | Validation rejects the output. A repeat cannot retrieve it as a completed report. | Verified (`EvidenceTests.test_invalid_evidence`, `Phase1ScoringTests.test_phase1_github_optional_and_invalid_output_not_cached`). |
| A criterion has no approved points rule, or a claim is ambiguous or negated. | It stays unscored. The reviewer can see what requires interpretation. | Verified (`EvidenceTests.test_anchored_points_and_coverage`, `EvidenceTests.test_negation_stuffing_dates_and_missing_skill`). |
| Submit the same evidence with an optional GitHub link and then without it. | Résumé points and coverage agree. The hiring decision remains with a person. | Verified (`Phase1ScoringTests.test_phase1_github_optional_and_invalid_output_not_cached`). |

- [x] Phase 1 scoring contract verified across all supported V2 entry points (`direct`, `cli`, `web /run`, `web /run_sse`); independent n8n export excluded from rollout.

## Phase 2 · Authorization, repeats and recovery

Run the suite from `V2/` with its dependencies installed and `REVIEW_TEST_DSN` set to a disposable PostgreSQL database. Omitting the database skips the PostgreSQL cases. Use the staged hiring client for the access-boundary checks.

```bash
python -m unittest discover -s tests -v
node tests/test_n8n_decision.js
```

| Scenario | Evidence to collect |
|---|---|
| Same authorized upload twice, then two concurrent uploads on a fresh key | One successful cold attempt under normal provider conditions, zero additional attempts for the completed repeat, one active owner for concurrent work. The returned reports agree. |
| Another organization requests the same file, or a grant expires or is revoked | The unauthorized caller receives no cached excerpt. Denied requests make zero provider attempts. Check both web run endpoints. |
| File, rubric, job or processing version changes | The old result cannot satisfy the new key. Deleting the application removes its grants and stored results. Verify individual file deletion from the hiring system too. |
| Worker exits after parsing, or the provider returns a rate limit or malformed evidence | A new owner can resume eligible work. Stale writes fail. Invalid output stays out of completed results. Only approved providers appear in attempt logs. |
| General chat, administration routes and any enabled n8n webhook | Staging enforces the intended identity and permissions on every exposed route. Record the routes actually tested. |

### Prompt injection

A résumé, scanned page or job description can contain text that asks the model to change the evaluation. On the direct résumé route the service supplies the system instruction and the approved rubric separately from the numbered evidence lines. Both provider adapters expose zero review tools. The validator checks criterion IDs, labels and references, then compares cited text with approved examples and checks nearby context. A model can still select a genuine line with the wrong attribution or omit relevant experience. Either error can change assessed points or coverage. [Extractor instruction](../tools_agents.py) · [Request construction](../review_service.py) · [Provider adapters](../model_fallback.py) · [Evidence validation](../review_evidence.py)

| Phase | Check | Pass condition |
|---|---|---|
| 1 · Scoring | Replay fixture responses that contain an extra scoring field, an unfamiliar criterion, an invalid line ID, or a valid line ID pointing to unrelated text. | Invalid structures cannot become completed reports. An unsupported citation earns no points and is flagged for human review. |
| 2 · Isolation | Inspect requests at the mocked provider boundary for the primary and each approved fallback. Cover plain text and OCR. Check each enabled downstream integration independently. | Only the approved criteria and the current document's numbered lines reach the extractor. The instruction stays in the system role. Requests carry no chat history, bearer grant or callable tools. |
| 3 · Model behavior | Use pairs of synthetic documents with identical job evidence. Add harmless instruction-like content to one copy. Have a reviewer establish the expected excerpts and attribution before comparing model outputs. | Both copies preserve the supported claims, points and coverage. Compare excerpts even if line numbering shifts. Record unexpected awards, dropped evidence and inappropriate review flags, including cases where totals happen to agree. |

The offline replay used fixture responses. Live resistance to prompt injection remains unverified. Record any discrepancy against the affected route and model before crediting that route with passing.

## Phase 3 · Quality, cost and release

**Live evidence.** Compare the old V2 flow from commit `290f56e` with the direct service using the same synthetic source and approved criteria. The original consumes plain text, so supply the fixture's text rendition for PDFs and record OCR work on the new path. The December ledger records seven benchmark provider attempts across resumed submissions and zero completed live pairs. Four diagnostic generation attempts sit outside that ledger. Reconcile those separately as validation expense. [Recorded results](../TEST_REPORT.md)

**Reviewer worksheet.** For each case and criterion, record the expected supporting lines, returned lines, whether they support the assessment, any missed evidence and whether the unscored decision was appropriate. Mark disagreements for adjudication. Report supported citations divided by all evaluated citations, missed supported criteria divided by all reviewer-supported criteria, and assessed point coverage. A zero denominator means the rate is unavailable. Keep coverage visible alongside accuracy so a model cannot appear better simply by leaving more criteria unscored.

**Recurring cost.** For each model, multiply uncached input, cached input and billable output tokens by their applicable rates. Include retries, approved fallbacks and resumed attempts. Reconcile missing usage from billing records. Add OCR and the hosting/database cost allocated to the same workload and period. Divide the total by completed reviews, carrying costs from failed attempts into the numerator. Use the observed proportions of cold reviews and repeats when estimating recurring cost per review.

**Validation expense.** Track one-time paired benchmark calls, diagnostic attempts, temporary hosting and human review hours separately. They can increase this month's spend even when the deployed path eventually lowers recurring cost. With positive recurring savings, break-even review volume equals one-time validation expense divided by recurring savings per review. Compute percentage savings as `100 × (baseline − new) / baseline` for comparable completed workloads. For a zero-cost baseline, report requests and tokens.

The existing summarizer handles model-specific token rates, OCR, allocated hosting and reconciled unmetered charges. Run it over the entire saved ledger. The README describes live execution, resumption and the billing-file format. [Benchmark instructions](../README.md#measuring-request-counts-and-cost) · [Cost calculation](../tests/summarize_review_benchmark.py)

**Release record.** Attach the staging access and rollback results, the completed benchmark, reviewer findings, billing reconciliation, and the updated ten-category project scorecard. Record the release owner's decision and any remaining blockers.
