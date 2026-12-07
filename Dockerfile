FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY datasets ./datasets
COPY scripts ./scripts

RUN uv sync --frozen --no-dev --no-editable || uv sync --frozen --no-dev

EXPOSE 8000

CMD ["uv", "run", "uvicorn", "triage_engine.main:app", "--host", "0.0.0.0", "--port", "8000"]
