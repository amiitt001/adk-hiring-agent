"""Ordered, per-request fallback for the hiring agent's model calls."""

import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import aclosing
from copy import deepcopy
from functools import cached_property

import anyio
import httpx
from aiohttp import ClientConnectionError
from google.adk.models.base_llm import BaseLlm
from google.adk.models.google_llm import Gemini
from google.genai import Client
from google.genai.errors import ClientError
from pydantic import Field, SecretStr

logger = logging.getLogger(__name__)


class KeyedGemini(Gemini):
    api_key: SecretStr = Field(exclude=True, repr=False)

    @cached_property
    def api_client(self):
        return Client(api_key=self.api_key.get_secret_value(), vertexai=False)


def is_unavailable(error):
    if isinstance(error, (TimeoutError, ConnectionError, httpx.TransportError, ClientConnectionError)):
        return True
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    if isinstance(error, ClientError) and status == 400:
        payload = error.details
        # Some SDK transports wrap Google's JSON error body in a message string.
        if isinstance(payload, dict) and not ("error" in payload or "details" in payload):
            try:
                payload = json.loads(payload.get("message", ""))
            except (TypeError, ValueError):
                return False
        body = payload.get("error", payload) if isinstance(payload, dict) else None
        details = body.get("details") if isinstance(body, dict) else None
        return isinstance(details, list) and any(
            isinstance(detail, dict) and detail.get("reason") == "API_KEY_INVALID"
            for detail in details
        )
    return isinstance(status, int) and (status in (408, 429) or 500 <= status < 600)


def prepare_tool_history(contents, provider):
    # Gemini may omit call IDs. Chat-completions providers require matching
    # IDs on calls and results, including parallel calls to the same tool.
    pending = defaultdict(deque)
    for message_index, message in enumerate(contents):
        parts = message.parts or []
        if isinstance(provider, Gemini):
            # Gemini's documented placeholder for imported tool-call history.
            first_call = next((part for part in parts if part.function_call), None)
            if first_call and first_call.function_call.id and not first_call.thought_signature:
                first_call.thought_signature = b"skip_thought_signature_validator"
            continue
        for part_index, part in enumerate(parts):
            call, result = part.function_call, part.function_response
            if call and not call.id:
                call.id = f"call_{message_index}_{part_index}"
                pending[call.name].append(call.id)
            if result and not result.id and pending[result.name]:
                result.id = pending[result.name].popleft()
            # Thought signatures are provider-specific metadata.
            if part.thought_signature and not part.thought:
                part.thought_signature = None


class FallbackModel(BaseLlm):
    providers: tuple[BaseLlm, ...] = Field(exclude=True, repr=False)
    first_response_timeout: float = Field(default=30, gt=0, allow_inf_nan=False)

    async def generate_content_async(self, llm_request, stream=False):
        for index, provider in enumerate(self.providers):
            # Both adapters modify the request. Keep messages/config isolated and
            # retain the original ADK tool instances (which may own live clients).
            attempt = llm_request.model_copy(update={
                "model": provider.model,
                "contents": deepcopy(llm_request.contents),
                "config": llm_request.config.model_copy(deep=True),
            })
            prepare_tool_history(attempt.contents, provider)
            responses = provider.generate_content_async(attempt, stream=stream)
            async with aclosing(responses):
                try:
                    with anyio.fail_after(self.first_response_timeout):
                        first = await anext(responses)
                except Exception as error:
                    if not is_unavailable(error) or index + 1 == len(self.providers):
                        raise
                    logger.warning("Model endpoint %d unavailable, trying endpoint %d", index + 1, index + 2)
                    continue
                # Once anything has been emitted, replay could duplicate tool calls.
                yield first
                async for response in responses:
                    yield response
                return


def use_vertexai(env):
    return env.get("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in ("1", "true", "yes", "on")


def build_model(model_name, env):
    vertex = use_vertexai(env)
    primary_key = None if vertex else (env.get("GOOGLE_API_KEY") or env.get("GEMINI_API_KEY"))
    keys = {} if vertex else dict.fromkeys(
        k.strip() for k in env.get("GEMINI_FALLBACK_KEYS", "").split(",") if k.strip()
    )
    keys.pop(primary_key, None)
    models = dict.fromkeys(m.strip() for m in env.get("MODEL_FALLBACKS", "").split(",") if m.strip())
    if not keys and not models:
        return model_name

    providers = [Gemini(model=model_name)]
    providers.extend(KeyedGemini(model=model_name, api_key=SecretStr(key)) for key in keys)
    if models:
        from google.adk.models.lite_llm import LiteLlm

        providers.extend(LiteLlm(model=name, num_retries=0) for name in models)
    return FallbackModel(
        model=model_name,
        providers=tuple(providers),
        first_response_timeout=float(env.get("MODEL_TIMEOUT_SECONDS", "30")),
    )


# Review traffic uses the provider SDKs directly. This avoids ADK request
# tracing and allows exactly one transport attempt per measured endpoint call.
def approved_review_models(env):
    names = tuple(dict.fromkeys(n.strip() for n in env.get("RESUME_APPROVED_MODELS", "").split(",") if n.strip()))
    if any(not re.fullmatch(r"(?:gemini-[\w.-]+|openai/[\w.-]+)", n) for n in names):
        raise ValueError("Invalid approved review model")
    return names


def review_metric(event, **counts):
    logging.getLogger("uvicorn.error.resume").info("resume_metric %s", json.dumps({"event": event, **counts}, sort_keys=True))


async def review_provider(model, instruction, payload, timeout):
    if model.startswith("openai/"):
        from openai import AsyncOpenAI

        async with AsyncOpenAI(base_url="https://api.openai.com/v1", max_retries=0, timeout=timeout) as client:
            reply = await client.chat.completions.create(
                model=model.split("/", 1)[1],
                messages=[{"role": "system", "content": instruction}, {"role": "user", "content": payload}],
            )
        usage = reply.usage
        counts = {} if usage is None else {
            "input_tokens": usage.prompt_tokens,
            "cached_input_tokens": getattr(usage.prompt_tokens_details, "cached_tokens", 0) or 0,
            "billable_output_tokens": usage.completion_tokens,
        }
        return reply.choices[0].message.content, counts

    from google.genai import types

    if use_vertexai(os.environ):
        options = types.HttpOptions(timeout=int(timeout * 1000), retry_options=types.HttpRetryOptions(attempts=1))
        client = Client(
            vertexai=True,
            project=os.getenv("GOOGLE_CLOUD_PROJECT") or None,
            location=os.getenv("GOOGLE_CLOUD_LOCATION") or None,
            http_options=options,
        )
    else:
        options = types.HttpOptions(base_url="https://generativelanguage.googleapis.com",
                                    timeout=int(timeout * 1000), retry_options=types.HttpRetryOptions(attempts=1))
        client = Client(vertexai=False, api_key=os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY"),
                        http_options=options)
    async with client.aio as aio_client:
        result = await aio_client.models.generate_content(
            model=model, contents=payload, config=types.GenerateContentConfig(
                system_instruction=instruction, response_mime_type="application/json",
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            ),
        )
    usage = result.usage_metadata
    counts = {} if usage is None else {
        "input_tokens": usage.prompt_token_count,
        "cached_input_tokens": usage.cached_content_token_count or 0,
        "billable_output_tokens": (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0),
    }
    return result.text, counts


async def extract_with_fallback(models, instruction, payload, run_id, timeout=60):
    from openai import APIConnectionError

    for index, model in enumerate(models):
        start = time.monotonic()
        tags = {"run": run_id, "model": model, "attempt": index + 1}
        review_metric("provider_attempt", **tags)
        try:
            with anyio.fail_after(timeout):
                raw, usage = await review_provider(model, instruction, payload, timeout)
        except Exception as error:
            review_metric("provider_failure", **tags, error_type=type(error).__name__,
                          status=getattr(error, "status_code", None) or getattr(error, "code", None),
                          elapsed_ms=round(1000 * (time.monotonic() - start)))
            if index + 1 < len(models) and (is_unavailable(error) or isinstance(error, APIConnectionError)):
                continue
            raise
        review_metric("provider_response", **tags, **usage, elapsed_ms=round(1000 * (time.monotonic() - start)))
        return raw
    raise ValueError("No approved review provider")
