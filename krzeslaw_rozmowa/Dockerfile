ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-debian:bookworm
FROM ${BUILD_FROM}
ENV PIP_BREAK_SYSTEM_PACKAGES=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip3 install "aiohttp>=3.9,<4"
COPY app /app
WORKDIR /app
RUN python3 -m py_compile /app/server.py /app/godziny.py /app/lekki.py
CMD ["python3", "/app/server.py"]