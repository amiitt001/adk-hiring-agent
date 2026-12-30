"""Shared runtime configuration for the ADK agents."""

import os

from dotenv import load_dotenv

if __package__:
    from .model_fallback import build_model, use_vertexai
else:
    from model_fallback import build_model, use_vertexai

load_dotenv()

if use_vertexai(os.environ):
    # Remove API keys so google-genai and ADK use Vertex AI ADC instead.
    os.environ.pop("GEMINI_API_KEY", None)
    os.environ.pop("GOOGLE_API_KEY", None)
else:
    # google-adk's Gemini provider reads GOOGLE_API_KEY. Keep the public-facing
    # GEMINI_API_KEY name supported for existing deployments.
    if os.getenv("GEMINI_API_KEY") and not os.getenv("GOOGLE_API_KEY"):
        os.environ["GOOGLE_API_KEY"] = os.environ["GEMINI_API_KEY"]
    elif os.getenv("GOOGLE_API_KEY") and not os.getenv("GEMINI_API_KEY"):
        os.environ["GEMINI_API_KEY"] = os.environ["GOOGLE_API_KEY"]

DEFAULT_MODEL_NAME = "gemini-3.5-flash"
MODEL_NAME = os.getenv("MODEL_NAME", DEFAULT_MODEL_NAME).strip() or DEFAULT_MODEL_NAME
AGENT_MODEL = build_model(MODEL_NAME, os.environ)
