"""Summarize the entire paired JSONL ledger, including retries from resumed runs."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median


def summarize(rows, billing=None):
    summary = {}
    case_sets = {}
    for flow in ("original", "cold", "repeat"):
        runs = [r for r in rows if r["flow"] == flow]
        events = [e for r in runs for e in r["events"]]
        models = defaultdict(Counter)
        for e in events:
            if e["event"] == "provider_attempt":
                models[e["model"]]["attempts"] += 1
            elif e["event"] == "provider_response" and all(
                isinstance(e.get(k), int) for k in ("input_tokens", "billable_output_tokens")
            ):
                m = models[e["model"]]
                m["metered"] += 1
                m["input"] += e["input_tokens"] - e.get("cached_input_tokens", 0)
                m["cached_input"] += e.get("cached_input_tokens", 0)
                m["output"] += e["billable_output_tokens"]
        case_sets[flow] = {r["case"] for r in runs if r.get("ok", not r["report"].startswith("Review failed"))}
        ocr = sum(e.get("ocr_pages", 0) for e in events)
        summary[flow] = {
            "completed_cases": len(case_sets[flow]), "submissions": len(runs),
            "provider_attempts": sum(m["attempts"] for m in models.values()),
            "provider_failures": sum(e["event"] == "provider_failure" for e in events),
            "cache_hits": sum(e.get("state") == "hit" for e in events),
            "unknown_usage_attempts": sum(m["attempts"] - m["metered"] for m in models.values()),
            "median_latency_ms": median([r["elapsed_ms"] for r in runs]) if runs else None,
            "ocr_pages": ocr, "models": models,
            "missing_evidence": sum(e.get("missing_evidence", 0) for e in events),
            "unsupported_claims": sum(e.get("unsupported_claims", 0) for e in events),
        }
        if billing and runs and all(r["live"] for r in runs):
            rates = billing["per_million"]
            # Require an invoice amount for attempts without usage, even when
            # the operator confirms that amount is zero.
            unknown = summary[flow]["unknown_usage_attempts"]
            adjustment = billing.get("unmetered_charge", {}).get(flow) if unknown else 0
            if adjustment is not None:
                tokens = sum(m[k] * rates[n][k] / 1_000_000 for n, m in models.items()
                             for k in ("input", "cached_input", "output") if m[k])
                summary[flow]["operating_cost"] = (tokens + adjustment + ocr * billing["ocr_per_page"] +
                                                  billing["hosting"][flow])
    baseline = summary["original"].get("operating_cost")
    for flow in ("cold", "repeat"):
        new = summary[flow].get("operating_cost")
        if baseline and new is not None and case_sets[flow] == case_sets["original"] == set(range(1, 51)):
            summary[flow]["savings_percent"] = 100 * (baseline - new) / baseline
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("--billing", type=Path, help="Provider rates, invoice adjustments, OCR and hosting charges")
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.ledger.read_text().splitlines()]
    billing = json.loads(args.billing.read_text()) if args.billing else None
    print(json.dumps(summarize(rows, billing), indent=2))
