"""Conversation tools and the direct, session-bound résumé route."""

import json
import re

from google.adk.agents import LlmAgent
from google.adk.models.llm_response import LlmResponse
from google.adk.tools import AgentTool, FunctionTool
from google.genai import types

if __package__:
    from .review_evidence import Rubric
    from .review_service import ReviewOutcome, review_upload
    from .settings import AGENT_MODEL
    from .tools_agents import github_reviewer, github_validator, rubric_builder, verdict_synthesizer
else:
    from review_evidence import Rubric
    from review_service import ReviewOutcome, review_upload
    from settings import AGENT_MODEL
    from tools_agents import github_reviewer, github_validator, rubric_builder, verdict_synthesizer

CODE_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S | re.I)


def validate_rubric_draft(raw_text):
    """Strip an optional outer code fence and validate against the V2 Rubric model."""
    text = (raw_text or "").strip()
    match = CODE_FENCE.fullmatch(text)
    if match:
        text = match.group(1).strip()
    rubric = Rubric.model_validate_json(text)
    return rubric, json.dumps(rubric.model_dump(), indent=2, ensure_ascii=False)


def validate_rubric_tool(tool, args, tool_context, tool_response):
    """Validate RubricBuilder output before the root agent presents it."""
    if tool.name != "RubricBuilder":
        return None
    raw = tool_response.get("result", "") if isinstance(tool_response, dict) else str(tool_response or "")
    try:
        rubric, canonical = validate_rubric_draft(raw)
    except ValueError as error:
        tool_context.state["temp:validated_rubric"] = None
        tool_context.state["temp:rubric_error"] = (
            "Draft rubric validation failed against the V2 Rubric schema. "
            "Retry drafting valid rubric JSON before presenting it."
        )
        return {
            "status": "invalid",
            "error": (
                f"Invalid V2 Rubric JSON ({type(error).__name__}). Return a raw JSON array of criteria "
                "with criterion_id, description, max_points (>0), points (numbers keyed only by "
                "implemented/mentioned), and anchors (example string lists keyed by implemented/mentioned)."
            ),
        }
    tool_context.state["temp:validated_rubric"] = canonical
    tool_context.state["temp:rubric_error"] = None
    return {"status": "draft", "rubric": rubric.model_dump()}


def short_circuit_validated_rubric(callback_context, llm_request):
    """Return validated draft rubric JSON immediately without a redundant root LLM turn."""
    validated = callback_context.state.get("temp:validated_rubric")
    if not validated:
        return None
    callback_context.state["temp:validated_rubric"] = None
    callback_context.state["temp:rubric_error"] = None
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(
        text=f"Draft rubric (pending human approval):\n{validated}"
    )]))


def preserve_validated_rubric(callback_context, llm_response):
    """Keep the root agent from rewriting validated draft rubric JSON into Markdown."""
    validated = callback_context.state.get("temp:validated_rubric")
    error = callback_context.state.get("temp:rubric_error")
    if not validated and not error:
        return None
    parts = (llm_response.content.parts or []) if llm_response.content else []
    if any(p.function_call for p in parts):
        return None

    callback_context.state["temp:validated_rubric"] = None
    callback_context.state["temp:rubric_error"] = None
    if error and not validated:
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=error)]))

    text = "\n".join(p.text for p in parts if p.text and not p.thought).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        prefix = text[:start].casefold()
        if "draft" in prefix and "approv" in prefix and "#" not in prefix:
            try:
                parsed, _ = validate_rubric_draft(text[start:end + 1])
                if parsed.model_dump() == json.loads(validated):
                    return None
            except ValueError:
                pass
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(
        text=f"Draft rubric (pending human approval):\n{validated}"
    )]))


def is_review_session(session_id):
    return session_id.startswith("review-")


async def route_review(user_id, session_id, token, message) -> ReviewOutcome:
    """Called before the web runner can persist an upload or dispatch a model."""
    if not token:
        return ReviewOutcome("denied", "Review access denied.")
    parts = message.parts if message else []
    blobs = [p.inline_data for p in parts or [] if p.inline_data]
    if len(blobs) == 1 and all(p.inline_data or p.text for p in parts):
        data, mime = blobs[0].data, blobs[0].mime_type
    elif parts and all(p.text for p in parts):
        data = "\n".join(p.text for p in parts).encode()
        mime = "text/plain"
    else:
        return ReviewOutcome("human_review", "Supply one PDF or UTF-8 text document.")
    return await review_upload(user_id, session_id, token, data or b"", mime)


def guard_chat(callback_context):
    # Direct ADK clients do not carry authenticated HTTP upload credentials.
    message = callback_context.user_content
    parts = (message.parts or []) if message else []
    # Also protect older sessions whose history already contains a résumé
    # tool call or an uploaded file before this direct route was installed.
    has_review_history = any(
        p.inline_data or p.file_data or (p.function_call and p.function_call.name == "ResumeReviewer")
        for event in callback_context.session.events if event.content
        for p in (event.content.parts or [])
    )
    if is_review_session(callback_context.session.id) or has_review_history or any(
        p.inline_data or p.file_data for p in parts
    ):
        return types.Content(role="model", parts=[types.Part(
            text="Submit this document through your authenticated review session."
        )])
    if parts and all(p.text is not None and not p.function_call and not p.function_response for p in parts):
        greeting = "\n".join(p.text for p in parts).strip().casefold()
        if greeting in ("hi", "hi!", "hi."):
            return types.Content(role="model", parts=[types.Part(
                text="Hi! How can I help with your hiring review?"
            )])


root_agent = LlmAgent(
    name="ConversationalHiringOrchestrator",
    model=AGENT_MODEL,
    description="Supports rubric drafting, optional GitHub metadata and human evidence review.",
    before_agent_callback=guard_chat,
    before_model_callback=short_circuit_validated_rubric,
    after_tool_callback=validate_rubric_tool,
    after_model_callback=preserve_validated_rubric,
    tools=[AgentTool(agent=rubric_builder), FunctionTool(func=github_validator),
           AgentTool(agent=github_reviewer), AgentTool(agent=verdict_synthesizer)],
    instruction="""
Help recruiters collect job requirements and review job-related evidence. For a new job,
use RubricBuilder to draft criteria for human approval. Present the validated draft rubric
JSON array verbatim with draft status for human approval; never convert it into Markdown
prose. An application with an approved rubric goes directly to its authenticated review
session. Never rebuild a rubric for each applicant. Direct users to upload or paste the
résumé in the application’s review session. Keep résumé documents and reports out of the
general chat.

The review service supplies assessed points, assessed maximum and evidence coverage.
Preserve those values when summarizing. Leave missing or ambiguous evidence unscored.
For optional GitHub analysis, call github_validator with the supplied username only on
request. Use GitHubReviewer to explain returned public repository and one-year contribution
counts, availability and limitations. GitHub does not affect the résumé score.
On request use VerdictSynthesizer to summarize authorized evidence for a human reviewer.
Never rank candidates, recommend an employment decision or infer protected characteristics.
""",
)
