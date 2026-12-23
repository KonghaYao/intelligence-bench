FROM golang:1.22-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    GO111MODULE=on \
    GOPROXY=off

RUN apt-get update && \
    apt-get install -y --no-install-recommends python3 git gcc libc6-dev && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /workspace/nightflow
COPY workspace/ /workspace/nightflow/

RUN git init -q && \
    git config user.email "bench@example.invalid" && \
    git config user.name "intelligence-bench" && \
    git add -A && \
    git commit -q -m "baseline" && \
    git tag baseline

WORKDIR /workspace/nightflow
