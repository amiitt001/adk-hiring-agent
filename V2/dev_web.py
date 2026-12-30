"""Loopback-only ADK development UI for local rubric drafting and debugging."""

import json
import os
from pathlib import Path

from fastapi.responses import JSONResponse
from google.adk.cli.fast_api import get_fast_api_app
from google.genai import types
from pydantic import ValidationError

from agent import is_review_session, route_review
from review_document import MAX_BYTES
from review_web import format_review_response, read_bounded_body, review_lifespan

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
bind_host = os.getenv("HOST", "127.0.0.1")
if bind_host not in LOOPBACK_HOSTS:
    raise RuntimeError("ADK development UI must remain private on a loopback host.")

CHAT_INSTRUCTIONS = """### Hiring Review Assistant

This assistant supports rubric drafting, optional public GitHub checks, and human-reviewed evidence summaries. A human reviewer makes every employment decision.

1. **Draft a rubric:** Paste a job description here to generate candidate-independent criteria for human approval.
2. **Review a résumé:** Submit a PDF or UTF-8 résumé through your authenticated `review-...` session (or `./run.sh review "$REVIEW_USER_ID" "$REVIEW_SESSION_ID" candidate.pdf`), not in general chat.
3. **Optional GitHub & summary:** Ask to verify a public GitHub username or summarize authorized review evidence for human review.
"""

app = get_fast_api_app(agents_dir=str(Path(__file__).parent / "adk_agents"), web=True, lifespan=review_lifespan,
                       bind_host=bind_host)


@app.middleware("http")
async def review_before_history(request, call_next):
    if request.method == "GET" and request.url.path == "/dev/build_graph/hiring_agent":
        response = await call_next(request)
        if response.status_code != 200:
            return response
        payload = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
        payload["readme"] = CHAT_INSTRUCTIONS
        headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-type")}
        return JSONResponse(payload, status_code=response.status_code, headers=headers)
    if request.method != "POST" or request.url.path not in ("/run", "/run_sse"):
        return await call_next(request)

    try:
        body = await read_bounded_body(request, 2 * MAX_BYTES)
    except OverflowError:
        return JSONResponse({"error": "Upload exceeds the request limit."}, status_code=413)
    request._body = body
    try:
        data = json.loads(body)
        session = data.get("sessionId", data.get("session_id", ""))
        user = data.get("userId", data.get("user_id", ""))
        if not isinstance(session, str) or not isinstance(user, str):
            raise ValueError
        if not is_review_session(session):
            msg = data.get("newMessage", data.get("new_message")) or {}
            if any(k in part for part in msg.get("parts", []) for k in
                   ("inlineData", "inline_data", "fileData", "file_data")):
                return JSONResponse({"error": "Upload in your authenticated review session."}, status_code=400)
            return await call_next(request)
        if data.get("appName", data.get("app_name")) != "hiring_agent":
            raise ValueError
        auth = request.headers.get("Authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return JSONResponse({"error": "Review access denied."}, status_code=401)
        message = types.Content.model_validate(data.get("newMessage", data.get("new_message")))
    except (AttributeError, TypeError, ValueError, ValidationError):
        return JSONResponse({"error": "Invalid review request."}, status_code=400)

    outcome = await route_review(user, session, token, message)
    return format_review_response(request.url.path, outcome)
