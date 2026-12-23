FROM golang:1.22-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CGO_ENABLED=1 \
    GOPROXY=off

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 git gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace/queueboard
COPY workspace/ /workspace/queueboard/

RUN git init -q \
    && git config user.email "bench@example.invalid" \
    && git config user.name "intelligence-bench" \
    && git add -A \
    && git commit -q -m "baseline" \
    && git tag baseline

WORKDIR /workspace/queueboard
