FROM python:3.12-slim
# conntrack + iproute2 are only used with ENABLE_NETFLOW=1
RUN apt-get update && apt-get install -y --no-install-recommends conntrack iproute2 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY exporter.py freebox_pair.py ./
COPY viz ./viz
ENV STATE_DIR=/data
VOLUME /data
EXPOSE 9877
CMD ["python3", "-u", "/app/exporter.py"]
