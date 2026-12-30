FROM python:3.11-slim

WORKDIR /app

RUN addgroup --system app && adduser --system --ingroup app --home /home/app app

RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr-eng && rm -rf /var/lib/apt/lists/*
ENV TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app \
    __init__.py \
    agent.py \
    github.py \
    model_fallback.py \
    review_document.py \
    review_evidence.py \
    review_service.py \
    review_store.py \
    review_web.py \
    settings.py \
    tools_agents.py \
    start.sh \
    ./
COPY --chown=app:app sql/resume_reviews.sql ./sql/resume_reviews.sql

RUN chmod +x start.sh

USER app

ENV PORT=8080
ENV HOST=0.0.0.0

EXPOSE 8080

CMD ["./start.sh"]
