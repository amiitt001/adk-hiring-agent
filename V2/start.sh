#!/bin/bash
set -e

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

PORT="${PORT:-8080}"
HOST="${HOST:-127.0.0.1}"

echo "========================================================"
echo "🚀 ADK Hiring Agent Server Initializing"
echo "   Host: $HOST | Port: $PORT"
echo "========================================================"

VERTEX_FLAG="$(printf '%s' "${GOOGLE_GENAI_USE_VERTEXAI:-}" | tr '[:upper:]' '[:lower:]')"
if [ "$VERTEX_FLAG" = "1" ] || [ "$VERTEX_FLAG" = "true" ] || [ "$VERTEX_FLAG" = "yes" ] || [ "$VERTEX_FLAG" = "on" ]; then
    if [ -z "${GOOGLE_CLOUD_PROJECT:-}" ]; then
        echo "ERROR: GOOGLE_CLOUD_PROJECT must be configured when GOOGLE_GENAI_USE_VERTEXAI is enabled." >&2
        exit 1
    fi
    unset GEMINI_API_KEY GOOGLE_API_KEY
else
    # Synchronize GEMINI_API_KEY and GOOGLE_API_KEY
    if [ -n "$GEMINI_API_KEY" ] && [ -z "$GOOGLE_API_KEY" ]; then
        export GOOGLE_API_KEY="$GEMINI_API_KEY"
    elif [ -n "$GOOGLE_API_KEY" ] && [ -z "$GEMINI_API_KEY" ]; then
        export GEMINI_API_KEY="$GOOGLE_API_KEY"
    fi

    if [ -z "$GEMINI_API_KEY" ] && [ -z "$GOOGLE_API_KEY" ]; then
        echo "ERROR: GEMINI_API_KEY (or GOOGLE_API_KEY), or GOOGLE_GENAI_USE_VERTEXAI=true with GOOGLE_CLOUD_PROJECT, must be configured." >&2
        echo "The interactive launcher is local-only and is not exposed as a public setup endpoint." >&2
        exit 1
    fi
fi

echo "Starting Hiring Review Server on ${HOST}:${PORT}..."
export HOST
exec python3 -m uvicorn review_web:app --host "$HOST" --port "$PORT"
