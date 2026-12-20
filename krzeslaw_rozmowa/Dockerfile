ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-debian:bookworm
FROM ${BUILD_FROM}
ENV PIP_BREAK_SYSTEM_PACKAGES=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip3 install "aiohttp>=3.9,<4" "numpy<3" "sherpa-onnx>=1.12,<3"
# 0.1.34: model odcisku glosu CAM++ (wespeaker, VoxCeleb), ok. 28 MB
RUN mkdir -p /app && python3 -c "import urllib.request; urllib.request.urlretrieve('https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_CAM++.onnx', '/app/campp.onnx')"
COPY app /app
WORKDIR /app
RUN python3 -m py_compile /app/server.py /app/godziny.py /app/lekki.py /app/odcisk.py
CMD ["python3", "/app/server.py"]
