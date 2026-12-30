"""Authenticated hiring-client routes only. Keep ADK dev UI and admin routes private."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
import os
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from google.adk.events import Event
from google.adk.events.event_actions import EventActions
from google.genai import types
from pydantic import ValidationError

from agent import is_review_session, route_review
from review_document import MAX_BYTES
from review_store import purge_expired

HTTP_STATUS = {
    "completed": 200,
    "pending": 202,
    "denied": 403,
    "human_review": 422,
    "unavailable": 503,
}


async def expiry_worker(dsn):
    while True:
        try:
            await asyncio.to_thread(purge_expired, dsn)
        except Exception:
            logging.getLogger("uvicorn.error").warning("Review retention cleanup failed")
        await asyncio.sleep(60)


@asynccontextmanager
async def review_lifespan(app):
    dsn = os.getenv("REVIEW_DATABASE_URL")
    task = asyncio.create_task(expiry_worker(dsn)) if dsn else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(lifespan=review_lifespan, docs_url=None, redoc_url=None, openapi_url=None)


async def read_bounded_body(request: Request, limit: int = 2 * MAX_BYTES) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise OverflowError
        body.extend(chunk)
    return bytes(body)


def format_review_response(path: str, outcome) -> Response:
    if outcome.status != "completed":
        return JSONResponse(
            {
                "status": outcome.status,
                "cached": outcome.cached,
                "message": outcome.message,
                "error": outcome.message,
            },
            status_code=HTTP_STATUS[outcome.status],
            headers={"Cache-Control": "no-store", "X-Review-Status": outcome.status},
        )
    event = Event(
        author="ConversationalHiringOrchestrator",
        invocation_id=str(uuid4()),
        content=types.Content(role="model", parts=[types.Part(text=outcome.message)]),
        actions=EventActions(state_delta={"review_status": outcome.status, "cached": outcome.cached}),
    )
    encoded = event.model_dump_json(by_alias=True, exclude_none=True)
    headers = {"Cache-Control": "no-store", "X-Review-Status": outcome.status}
    if path == "/run_sse":
        return Response(f"data: {encoded}\n\n", media_type="text/event-stream", headers=headers)
    return Response(f"[{encoded}]", media_type="application/json", headers=headers)


@app.post("/run")
@app.post("/run_sse")
async def handle_review(request: Request) -> Response:
    try:
        body = await read_bounded_body(request)
    except OverflowError:
        return JSONResponse({"status": "human_review", "message": "Upload exceeds the request limit.",
                             "error": "Upload exceeds the request limit."}, status_code=413)
    try:
        data = json.loads(body)
        session = data.get("sessionId", data.get("session_id", ""))
        user = data.get("userId", data.get("user_id", ""))
        if not isinstance(session, str) or not isinstance(user, str):
            raise ValueError
        if data.get("appName", data.get("app_name")) != "hiring_agent":
            raise ValueError
        message = types.Content.model_validate(data.get("newMessage", data.get("new_message")))
    except (AttributeError, TypeError, ValueError, ValidationError):
        return JSONResponse({"status": "human_review", "message": "Invalid review request.",
                             "error": "Invalid review request."}, status_code=400)

    auth = request.headers.get("Authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return JSONResponse({"status": "denied", "message": "Review access denied.",
                             "error": "Review access denied."}, status_code=401)
    if not is_review_session(session):
        return JSONResponse({"status": "denied", "message": "Review access denied.",
                             "error": "Review access denied."}, status_code=403)

    outcome = await route_review(user, session, token, message)
    return format_review_response(request.url.path, outcome)
