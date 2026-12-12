FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir \
    fastapi==0.165.2 \
    uvicorn[standard]==0.55.0 \
    httpx==0.29.0 \
    opentelemetry-sdk==1.46.1 \
    opentelemetry-exporter-otlp-proto-http==1.46.1 \
    opentelemetry-instrumentation-fastapi==0.67b1 \
    opentelemetry-instrumentation-httpx==0.67b1 \
    "psycopg[binary]==3.3.10" \
    psycopg-pool==3.3.4 \
    pydantic==2.14.4 \
    pydantic-settings==2.16.4 \
    python-dotenv==1.2.4

COPY common/ /app/common/
COPY services/ /app/services/
COPY chaos/ /app/chaos/

CMD ["uvicorn", "services.gateway.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
