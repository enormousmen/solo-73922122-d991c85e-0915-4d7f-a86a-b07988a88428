FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY catalog ./catalog

# Create the cache directory and the runtime user *before* declaring the
# volume; Docker discards filesystem changes made to a VOLUME path afterwards.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data /app

ENV CACHE_DATA_DIR=/data \
    CACHE_CATALOG=/app/catalog/catalog.yaml \
    PORT=8080

VOLUME ["/data"]

USER appuser

EXPOSE 8080

CMD ["python", "-m", "app.main"]
