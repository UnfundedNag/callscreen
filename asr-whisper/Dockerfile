# Whisper ASR connector (server.js): faster-whisper over Wyoming, Vosk fallback.
FROM node:24-alpine
# Alpine fixes that land after the base image is built (2026-11-03); rebuild with `docker compose -p callscreen build --pull asr`.
# npm is not needed at runtime; its bundled deps (undici, ip-address, glob, minimatch) carry CVEs npm has not fixed.
RUN apk upgrade --no-cache \
 && rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx
WORKDIR /app
COPY server.js .
USER node
CMD ["node", "server.js"]
