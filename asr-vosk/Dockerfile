# Upstream avr-asr-vosk:1.0.0 (May 2025, still the newest tag) ships Debian 11
# packages from 2023, including glibc with CVE-2023-4911 (CISA KEV). Same image,
# with Debian's security updates applied. Rebuild to pick up new ones:
#   docker compose -p callscreen build --pull asr && docker compose -p callscreen up -d asr
FROM agentvoiceresponse/avr-asr-vosk:1.0.0
USER root
# Debian 11 support ended 2026-08; its packages now live on archive.debian.org.
RUN printf '%s\n' \
      'deb http://archive.debian.org/debian bullseye main' \
      'deb http://archive.debian.org/debian-security bullseye-security main' \
      'deb http://archive.debian.org/debian bullseye-updates main' > /etc/apt/sources.list \
 && apt-get -o Acquire::Check-Valid-Until=false update \
 && DEBIAN_FRONTEND=noninteractive apt-get -y upgrade \
 && rm -rf /var/lib/apt/lists/*
USER node
# 2026-11-03: upstream ships no package.json/lockfile; re-resolve its three declared
# deps (dotenv ^16, express ^4, vosk ^0.3) in-range so Debian-era express/tar/minimatch
# CVEs clear. package.json is upstream's (github agentvoiceresponse/avr-asr-vosk, 1.0.0).
USER root
COPY package.json /usr/src/app/package.json
# vosk -> ffi-napi/ref-napi need a native build; the base image has no toolchain, so add it for the install and purge it after.
RUN apt-get -o Acquire::Check-Valid-Until=false update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 make g++ \
 && cd /usr/src/app && rm -rf node_modules && npm install --omit=dev --no-audit --no-fund \
 && npm cache clean --force && chown -R node:node /usr/src/app \
 && apt-get purge -y --auto-remove python3 make g++ && rm -rf /var/lib/apt/lists/* \
 && rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx
USER node
