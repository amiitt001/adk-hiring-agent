"""One logical review per authorized submission, including zero-request cache hits."""

import asyncio
from dataclasses import dataclass
import json
import os
import time
from typing import Literal
from uuid import uuid4

import anyio
from pydantic import ValidationError

if __package__:
    from .model_fallback import approved_review_models, extract_with_fallback, review_metric
    from .review_document import Document, PARSER_VERSION, ReviewPaused, parse_document
    from .review_evidence import SCORING_VERSION, assess
    from .review_store import ReviewStore, digest
    from .tools_agents import RESUME_INSTRUCTION
else:
    from model_fallback import approved_review_models, extract_with_fallback, review_metric
    from review_document import Document, PARSER_VERSION, ReviewPaused, parse_document
    from review_evidence import SCORING_VERSION, assess
    from review_store import ReviewStore, digest
    from tools_agents import RESUME_INSTRUCTION

ReviewStatus = Literal["completed", "pending", "human_review", "denied", "unavailable"]
EXIT_CODES = {
    "completed": 0,
    "denied": 1,
    "pending": 2,
    "human_review": 3,
    "unavailable": 4,
}


@dataclass(frozen=True)
class ReviewOutcome:
    status: ReviewStatus
    message: str
    cached: bool = False


async def review_upload(user_id, session_id, token, data, mime) -> ReviewOutcome:
    if not token:
        return ReviewOutcome("denied", "Review access denied.")
    dsn = os.getenv("REVIEW_DATABASE_URL")
    if not dsn:
        return ReviewOutcome("unavailable", "Review paused until the review database is configured.")
    store = ReviewStore(dsn, token, user_id, session_id)
    run = str(uuid4())
    started = time.monotonic()
    outcome = "failed"
    review_metric("logical_review", run=run)
    try:
        models = approved_review_models(os.environ)
        versions = [PARSER_VERSION, mime, digest(RESUME_INSTRUCTION.encode()), "extract-v1", models, SCORING_VERSION]
        file_digest, key, rubric, state, value = await asyncio.to_thread(store.claim, data, versions, run)
        review_metric("cache_lookup", run=run, review=key, state=state)
        if state == "hit":
            outcome = state
            return ReviewOutcome("completed", value, cached=True)
        if state == "pending":
            outcome = state
            return ReviewOutcome("pending", "Review pending. Repeat this upload to retrieve the completed result.")

        async def update(step, value=None):
            await asyncio.to_thread(store.update, file_digest, versions, key, run, step, value)

        async def renew():
            while True:
                await anyio.sleep(30)
                await update("renew")

        try:
            if not models:
                raise ReviewPaused("Review paused until a model is approved for résumé data.")
            async with anyio.create_task_group() as group:
                group.start_soon(renew)
                if value is None:
                    doc = await asyncio.to_thread(parse_document, data, mime)
                    await update("parsed", doc.model_dump())
                    review_metric("parsed", run=run, ocr_pages=doc.ocr_pages)
                else:
                    doc = Document.model_validate(value)
                    await update("renew")
                payload = json.dumps({"criteria": [c.model_dump(include={"criterion_id", "description", "anchors"})
                                                   for c in rubric.root], "lines": doc.lines}, ensure_ascii=False)
                raw = await extract_with_fallback(models, RESUME_INSTRUCTION, payload, run)
                try:
                    report, missing, unsupported = assess(raw, rubric, doc)
                except (TypeError, ValueError):
                    review_metric("invalid_response", run=run)
                    raise ReviewPaused("The model returned invalid evidence. Human review or a retry is required.") from None
                await update("finish", report)
                group.cancel_scope.cancel()
            review_metric("assessed", run=run, missing_evidence=missing, unsupported_claims=unsupported)
            outcome = "completed"
            return ReviewOutcome("completed", report, cached=False)
        finally:
            if outcome != "completed":
                try:
                    await update("release")
                except Exception:
                    pass  # Deletion, revocation and lease takeover must win.
    except ReviewPaused as error:
        return ReviewOutcome(error.status, str(error))
    except Exception as error:
        # anyio wraps errors from the heartbeat and body in an ExceptionGroup.
        causes = getattr(error, "exceptions", ())
        if causes and isinstance(causes[0], ReviewPaused):
            return ReviewOutcome(causes[0].status, str(causes[0]))
        if isinstance(error, ValidationError):
            return ReviewOutcome("human_review", "Review paused. Check the approved rubric configuration.")
        return ReviewOutcome("unavailable", "Review unavailable. Retry this upload or request human review.")
    finally:
        review_metric("review_end", run=run, outcome=outcome, elapsed_ms=round(1000 * (time.monotonic() - started)))


def main(argv=None) -> int:
    import argparse
    from getpass import getpass
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Upload one file to an authorized résumé review session.")
    parser.add_argument("user_id")
    parser.add_argument("session_id")
    parser.add_argument("document", type=Path)
    args = parser.parse_args(argv)
    if not args.session_id.startswith("review-"):
        parser.error("Use the review session ID issued for the application.")
    kind = {".txt": "text/plain", ".pdf": "application/pdf"}.get(args.document.suffix.lower())
    if not kind:
        parser.error("Supply a PDF or plain text file.")
    from review_document import MAX_BYTES

    with args.document.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    token = os.getenv("REVIEW_ACCESS_TOKEN") or getpass("Review access token: ")
    result = asyncio.run(review_upload(args.user_id, args.session_id, token, data, kind))
    print(result.message)
    return EXIT_CODES[result.status]


if __name__ == "__main__":
    raise SystemExit(main())
