# python 3.11 pinned: piper-phonemize has no 3.12+ wheels; audioop gone in 3.13
FROM python:3.11-slim
# Distro + pip toolchain fixes that land after the base image is built (2026-11-03).
# Rebuild with `docker compose -p callscreen build --pull <svc>`; never patch the running container.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir --upgrade pip setuptools wheel
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
ENV PORT=6011
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT}"]
