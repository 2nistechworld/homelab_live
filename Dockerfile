FROM python:3.13-slim
# conntrack + iproute2 are only used by the netflow integration
RUN apt-get update && apt-get install -y --no-install-recommends conntrack iproute2 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY exporter.py freebox_pair.py ./
COPY homelab ./homelab
COPY viz ./viz
ENV STATE_DIR=/data HOMELAB_CONFIG=/config/config.toml
VOLUME /data
EXPOSE 9877
CMD ["python3", "-u", "/app/exporter.py"]
