FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY pyproject.toml /app/
RUN pip install --no-cache-dir -i https://mirrors.cloud.tencent.com/pypi/simple \
    "fastapi>=0.110.0" "uvicorn[standard]>=0.27.0" "httpx>=0.27.0" "cryptography>=42.0.0" "pydantic>=2.6.0"

COPY server /app/server

EXPOSE 18019

CMD ["uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "18019"]
