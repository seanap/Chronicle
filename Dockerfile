FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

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
RUN install -d -m 0700 -o 10002 -g 10002 /app/state \
    && install -d -m 2750 -o 10002 -g 10001 /run/chronicle-coach
LABEL org.chronicle.install="1"

CMD ["python", "-m", "chronicle.worker"]
