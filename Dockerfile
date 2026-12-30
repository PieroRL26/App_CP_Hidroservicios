# Stage 1: compilar Tailwind CSS + DaisyUI localmente (carga rápida en 4G sin CDN runtime)
FROM node:20-alpine AS css-builder

WORKDIR /build
COPY package.json tailwind.config.js ./
RUN npm install --no-audit --no-fund
COPY templates ./templates
COPY static ./static
RUN npm run build:css

# Stage 2: imagen final Python ligera
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ERP_DB_PATH=/app/data/erp_acqua.db \
    TZ=America/Lima

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/* \
    && groupadd -r appuser && useradd -r -g appuser -u 10001 -m appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=css-builder /build/static/tailwind.min.css /app/static/tailwind.min.css
RUN mkdir -p /app/data /app/uploads/documentos /app/uploads/productos /app/uploads/sds /app/static/promos /app/backups \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1,172.16.0.0/12", "--no-server-header"]
