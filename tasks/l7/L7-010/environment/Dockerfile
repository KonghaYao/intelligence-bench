FROM node:20-bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 git \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NODE_ENV=production

WORKDIR /workspace

COPY workspace/ /workspace/atlas-press/
COPY baseline_setup.sh /tmp/baseline_setup.sh
COPY generate_workspace.py /tmp/generate_workspace.py

RUN bash /tmp/baseline_setup.sh /workspace/atlas-press \
    && rm -f /tmp/baseline_setup.sh /tmp/generate_workspace.py

WORKDIR /workspace/atlas-press

RUN git init -q \
    && git config user.email "bench@example.invalid" \
    && git config user.name "intelligence-bench" \
    && git add -A \
    && git commit -q -m "baseline" \
    && git tag baseline
