FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY masking.py store.py app.py ./
COPY templates ./templates
COPY static ./static

RUN useradd --system --uid 10001 --create-home projector \
    && mkdir -p /data \
    && chown -R projector:projector /data /app
USER projector

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=20s --timeout=3s --start-period=8s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)"

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "--timeout", "120", "app:app"]
