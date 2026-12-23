FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pytest==9.2.0
COPY workspace/ /workspace/exportguard/
COPY baseline_setup.sh /tmp/baseline_setup.sh
RUN bash /tmp/baseline_setup.sh /workspace/exportguard
WORKDIR /workspace/exportguard
RUN git init -q \
    && git config user.email "bench@example.invalid" \
    && git config user.name "intelligence-bench" \
    && git add -A \
    && git commit -q -m "baseline" \
    && git tag baseline
WORKDIR /workspace/exportguard
