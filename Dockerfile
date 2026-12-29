FROM python:3.12-slim
WORKDIR /app
COPY cloud_relay.py ./
COPY static ./static
ENV PORT=8080 CLOUD_DATA_DIR=/tmp/cloud_data
EXPOSE 8080
CMD ["python3", "cloud_relay.py"]
