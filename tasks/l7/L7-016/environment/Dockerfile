FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pytest==9.2.0
ENV INTELLIGENCE_BENCH_WORKSPACE=/workspace/checkout_service
COPY workspace/ /workspace/checkout_service/
WORKDIR /workspace/checkout_service
RUN git init -q \
    && git config user.email bench@example.invalid \
    && git config user.name intelligence-bench \
    && git add -A \
    && git commit -q -m baseline \
    && git tag baseline
