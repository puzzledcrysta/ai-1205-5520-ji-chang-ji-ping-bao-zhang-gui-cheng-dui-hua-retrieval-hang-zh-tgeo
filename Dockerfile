FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    AIRPORT_RAG_PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY src ./src
COPY docs ./docs
COPY tests ./tests
COPY configs ./configs
COPY sample_data ./sample_data

EXPOSE 8000

CMD ["python3", "-m", "airport_atc_rag.server", "--host", "0.0.0.0", "--port", "8000"]
