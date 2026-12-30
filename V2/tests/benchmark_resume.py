"""Paired 50-document replay. See README for live use and human review."""

import argparse
import asyncio
from contextlib import ExitStack
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.adk.agents.run_config import RunConfig
from google.adk.events import Event
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

import review_service
from review_fixtures import CLAIM, CRITERIA, SESSION, TOKEN, USER, database, synthetic
from settings import MODEL_NAME


def load_baseline(directory):
    spec = importlib.util.spec_from_file_location("original_hiring", directory / "__init__.py",
                                                 submodule_search_locations=[str(directory)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.root_agent


async def baseline_review(root, content):
    # The original accepts text. Seed the same approved criteria before each
    # upload so that neither flow pays for drafting a rubric in this comparison.
    sessions = InMemorySessionService()
    runner = Runner(app_name="hiring_agent", agent=root, session_service=sessions)
    try:
        session = await sessions.create_session(app_name="hiring_agent", user_id=USER)
        approved = "Review the next résumé against these approved criteria: " + json.dumps(CRITERIA)
        await sessions.append_event(session, Event(author=root.name, invocation_id="rubric",
            content=types.Content(role="model", parts=[types.Part(text=approved)])))
        msg = types.Content(role="user", parts=[types.Part(text=content)])
        result = ""
        async for event in runner.run_async(user_id=USER, session_id=session.id, new_message=msg,
                                            run_config=RunConfig(max_llm_calls=8)):
            if event.content and event.is_final_response():
                result = "\n".join(p.text for p in event.content.parts if p.text and not p.thought)
        return result
    finally:
        await runner.close()


async def compare(args):
    is_live = args.live
    # The synthetic baseline has no access to backup credentials or other
    # providers, even when the original checkout had fallbacks configured.
    with ExitStack() as resources:
        resources.enter_context(patch.dict(os.environ, GEMINI_FALLBACK_KEYS="", MODEL_FALLBACKS="",
                                           RESUME_APPROVED_MODELS=MODEL_NAME))
        root = load_baseline(args.baseline_v2.resolve())
        model = Gemini(model=MODEL_NAME, retry_options=types.HttpRetryOptions(attempts=1))
        root.model = model
        for tool in root.tools:
            if hasattr(tool, "agent"):
                tool.agent.model = model
        dsn = resources.enter_context(database(os.environ["REVIEW_TEST_DSN"]))
        resources.enter_context(patch.dict(os.environ, REVIEW_DATABASE_URL=dsn))
        events = []

        def record(event, **fields):
            events.append({"event": event, **fields})

        resources.enter_context(patch("review_service.review_metric", record))
        resources.enter_context(patch("model_fallback.review_metric", record))
        original = Gemini.generate_content_async

        async def measured(provider, request, stream=False):
            record("provider_attempt", model=provider.model)
            try:
                if is_live:
                    request.config.http_options = types.HttpOptions(timeout=120000)
                    async for resp in original(provider, request, stream):
                        if resp.usage_metadata:
                            u = resp.usage_metadata
                            record("provider_response", model=provider.model, input_tokens=u.prompt_token_count,
                                   cached_input_tokens=u.cached_content_token_count or 0,
                                   billable_output_tokens=(u.candidates_token_count or 0) + (u.thoughts_token_count or 0))
                        yield resp
                else:
                    if request.contents[-1].parts[0].function_response:
                        part = types.Part(text="Synthetic review received.")
                    elif "ResumeReviewer" in request.tools_dict:
                        part = types.Part.from_function_call(name="ResumeReviewer", args={"request": content})
                    else:
                        part = types.Part(text="Synthetic evidence report.")
                    yield LlmResponse(content=types.Content(role="model", parts=[part]))
            except Exception as exc:
                record("provider_failure", model=provider.model, error_type=type(exc).__name__,
                       status=getattr(exc, "code", None))
                raise

        resources.enter_context(patch.object(Gemini, "generate_content_async", measured))

        async def replay(model, instruction, payload, timeout):
            lines = json.loads(payload)["lines"]
            refs = [ref for ref, line in lines.items() if line == CLAIM]
            return json.dumps([{"criterion_id": "api", "evidence": "implemented" if refs else "unknown",
                                "lines": refs}, {"criterion_id": "docker", "lines": [], "evidence": "unknown"}]), {}
        if not is_live:
            resources.enter_context(patch("model_fallback.review_provider", replay))

        # Resume from successful stages and retain every prior billed attempt.
        # A cold result must be recreated if a repeat was interrupted, since
        # each benchmark invocation uses an isolated, disposable cache.
        completed = set()
        if args.resume:
            for line in args.output.read_text().splitlines():
                previous = json.loads(line)
                if previous["model"] != MODEL_NAME or previous["live"] != is_live:
                    raise ValueError("Resume requires the original model and mode")
                if previous.get("ok"):
                    completed.add((previous["case"], previous["flow"]))
        out = resources.enter_context(args.output.open("a" if args.resume else "x", encoding="utf-8"))
        for case in range(50):
            failed = []
            data, mime, content, expected = synthetic(case)
            for flow in ("original", "cold", "repeat"):
                if (case + 1, flow) in completed and (flow != "cold" or (case + 1, "repeat") in completed):
                    continue
                if flow == "repeat" and "cold" in failed:
                    continue
                events.clear()
                start = time.monotonic()
                try:
                    if flow == "original":
                        report = await asyncio.wait_for(baseline_review(root, content), timeout=240)
                    else:
                        outcome = await review_service.review_upload(USER, SESSION, TOKEN, data, mime)
                        report = outcome.message
                except Exception as exc:
                    if not any(e["event"] == "provider_failure" for e in events):
                        record("review_failure", error_type=type(exc).__name__)
                    report = f"Review failed ({type(exc).__name__})"
                row = {"case": case + 1, "flow": flow, "live": is_live, "model": MODEL_NAME,
                       "elapsed_ms": round(1000 * (time.monotonic() - start)), "events": events,
                       "file_sha256": hashlib.sha256(data).hexdigest(),
                       "synthetic_source": content, "expected_api_evidence": expected, "report": report}
                row["ok"] = not any(e["event"] in ("provider_failure", "review_failure") for e in events)
                if flow != "original":
                    row["ok"] &= any(e.get("outcome") in ("hit", "completed") for e in events)
                if not row["ok"]:
                    failed.append(flow)
                print(json.dumps(row), file=out, flush=True)
            if failed:
                raise SystemExit(f"Stopped at case {case + 1} after {failed}. Resume from the saved ledger.")
            if (case + 1) % 10 == 0:
                print(f"Completed {case + 1} paired cases", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-v2", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--live", action="store_true", help="Send synthetic documents to the configured primary Gemini model")
    parser.add_argument("--resume", action="store_true", help="Append retries and skip finished cases in an existing ledger")
    asyncio.run(compare(parser.parse_args()))
