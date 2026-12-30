#!/bin/bash
set -e

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "ERROR: Google ADK requires Python 3.10 or newer." >&2
    exit 1
fi

if [ ! -d "venv" ]; then
    echo "Creating virtual environment..."
    python3 -m venv venv
    ./venv/bin/pip install -r requirements.txt
fi

source venv/bin/activate

MODE="${1:-launcher}"

if [ "$MODE" = "review" ]; then
    shift
    exec python3 review_service.py "$@"
fi

if [ "$MODE" = "launcher" ] || [ "$MODE" = "setup" ]; then
    echo "🔑 Starting API Key Setup Launcher on http://localhost:8888..."
    python3 launcher.py
    exit 0
fi

# Check process environment first, then .env (either Gemini API key or Vertex AI ADC).
has_vertex_config() {
    { [ -n "${GOOGLE_GENAI_USE_VERTEXAI:-}" ] && [ -n "${GOOGLE_CLOUD_PROJECT:-}" ]; } \
    || { [ -f ".env" ] && grep -Eqi '^[[:space:]]*GOOGLE_GENAI_USE_VERTEXAI=(1|true|yes|on)[[:space:]]*$' .env 2>/dev/null \
         && grep -Eq '^[[:space:]]*GOOGLE_CLOUD_PROJECT=.+' .env 2>/dev/null; }
}

if ! has_vertex_config \
   && [ -z "${GEMINI_API_KEY:-}" ] && [ -z "${GOOGLE_API_KEY:-}" ] \
   && { [ ! -f ".env" ] || ! grep -Eq '^[[:space:]]*(GEMINI_API_KEY|GOOGLE_API_KEY)=.+' .env 2>/dev/null; }; then
    echo "--------------------------------------------------------"
    echo "⚠️  No valid GEMINI_API_KEY found in .env"
    echo "Starting interactive setup launcher at http://localhost:8888..."
    echo "--------------------------------------------------------"
    python3 launcher.py
    exit 0
fi

if [ "$MODE" = "web" ]; then
    echo "Starting Hiring Review Server on http://127.0.0.1:8080..."
    python3 -m uvicorn review_web:app --host 127.0.0.1 --port 8080
elif [ "$MODE" = "dev" ]; then
    echo "Starting private ADK Dev UI on http://127.0.0.1:8080..."
    HOST=127.0.0.1 python3 -m uvicorn dev_web:app --host 127.0.0.1 --port 8080
else
    echo "Starting ADK CLI..."
    adk run adk_agents/hiring_agent
fi
