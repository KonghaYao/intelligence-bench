FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir pytest==9.2.0
COPY workspace/ /workspace/annotation-dispatch/
WORKDIR /workspace/annotation-dispatch
