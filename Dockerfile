# QR Print cloud relay. The relay holds NO AI key (AI runs on
# the shop PC after operator approval) — never add
# OPENAI_API_KEY / OPENROUTER_API_KEY here.
FROM python:3.12-slim
WORKDIR /app
COPY requirements-cloud.txt ./
RUN pip install --no-cache-dir -r requirements-cloud.txt
# cloud_relay imports api_v1; cloud preview imports
# sheet_engine + doc_print lazily — all must be in the image
# (the old Dockerfile copied only cloud_relay.py and crashed).
COPY cloud_relay.py api_v1.py sheet_engine.py doc_print.py ./
COPY static ./static
# Persistent storage: mount a volume/disk at /data in
# production so shops/keys/settings/ledger survive restarts.
ENV PORT=8080 DATA_DIR=/data TRUSTED_PROXY_COUNT=1 \
    CLOUD_PREVIEW_CONCURRENCY=2 PYTHONUNBUFFERED=1
RUN mkdir -p /data && useradd --system --uid 10001 relay \
    && chown -R relay /app /data
USER relay
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python3 -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/health', timeout=4)"
CMD ["python3", "cloud_relay.py"]
