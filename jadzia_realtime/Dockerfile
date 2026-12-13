# Fork radecki07 (D-ZAK-01): upstream TristanBrotherton/voicepe-realtime pinned
# at 051eab4ac872a65b2a5e9e7129cbe1fb930df6e6, patched at build time with jadzia_patch.py (ElevenLabs TTS output).
ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-debian:bookworm
FROM ${BUILD_FROM}

ENV PIP_BREAK_SYSTEM_PACKAGES=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-dev build-essential ffmpeg libsndfile1 curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ARG UPSTREAM_SHA=051eab4ac872a65b2a5e9e7129cbe1fb930df6e6
COPY jadzia_patch.py /tmp/jadzia_patch.py
RUN mkdir -p /tmp/up && cd /tmp/up \
    && curl -fsSL -o up.tar.gz https://github.com/TristanBrotherton/voicepe-realtime/archive/${UPSTREAM_SHA}.tar.gz \
    && tar xzf up.tar.gz \
    && SRC=/tmp/up/voicepe-realtime-${UPSTREAM_SHA}/openai_realtime_voice_agent \
    && python3 /tmp/jadzia_patch.py $SRC/app $SRC/root/run.sh \
    && python3 -m py_compile $SRC/app/main.py $SRC/app/websocket_handler.py \
    && mkdir -p /tmp/app_build && cp $SRC/pyproject.toml /tmp/app_build/ && cp -r $SRC/app /tmp/app_build/app \
    && pip3 install /tmp/app_build \
    && cp -r $SRC/app /app \
    && cp -r $SRC/root/. / \
    && rm -rf /tmp/app_build /tmp/up

RUN mkdir -p /opt/voiceprint \
    && curl -fsSL -o /opt/voiceprint/embedder.onnx \
       https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/nemo_en_titanet_large.onnx

RUN chmod a+x /run.sh

WORKDIR /
CMD ["/run.sh"]
