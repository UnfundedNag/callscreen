#!/usr/bin/env bash
# UFW rules for the Telnyx trunk — DRAFT, review before running.
# Source of truth: https://sip.telnyx.com/ (fetched 2026-08-20; RE-VERIFY at
# apply time — Telnyx adds ranges occasionally).
#
# Model: Telnyx sends SIP to us on 5060/udp and RTP to our fixed range
# 10000-10199/udp. Nothing else may reach those ports. Our outbound replies
# are covered by UFW's default stateful accept.
set -euo pipefail

# --- SIP signaling ---
# 192.76.120.10 / 64.16.250.10: US anycast (sip.telnyx.com)
# 192.76.120.14: US UAC address Telnyx ORIGINATES INVITEs from toward us
# 192.76.120.128/26, 192.76.120.192/27: AMER signaling pools (support KB)
for src in 192.76.120.10 64.16.250.10 192.76.120.14 \
           192.76.120.128/26 192.76.120.192/27; do
  ufw allow from "$src" to any port 5060 proto udp comment 'telnyx-sip'
done

# --- RTP media ranges (global list; media POP can differ from signaling) ---
for net in \
  36.255.198.128/25 \
  50.114.136.128/25 \
  50.114.144.0/21 \
  64.16.226.0/24 64.16.227.0/24 64.16.228.0/24 64.16.229.0/24 64.16.230.0/24 \
  64.16.248.0/24 64.16.249.0/24 \
  103.115.244.128/25 \
  103.115.247.0/24 \
  185.246.41.128/25 \
  185.246.42.128/28; do
  ufw allow from "$net" to any port 10000:10199 proto udp comment 'telnyx-rtp'
done

# --- Internal: screener container -> host Asterisk ARI (channel control) ---
ufw allow from 10.213.99.0/24 to any port 8088 proto tcp comment 'callscreen-ari'

ufw status numbered
