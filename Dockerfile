FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY chronicle/*.py /app/chronicle/
COPY chronicle/stat_modules/*.py /app/chronicle/stat_modules/
COPY coach_service/*.py /app/coach_service/
COPY static/ /app/static/
COPY templates/*.html /app/templates/
COPY ai/chronicle_companion/prompts/*.md /app/ai/chronicle_companion/prompts/
COPY ai/editor_assistant/SYSTEM_PROMPT.md /app/ai/editor_assistant/
RUN mkdir -p /app/state

CMD ["python", "-m", "chronicle.worker"]
