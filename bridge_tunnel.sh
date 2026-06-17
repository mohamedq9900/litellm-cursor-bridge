#!/usr/bin/env bash
# cloudflared HTTP/2 quick tunnel -> 127.0.0.1:4001, writes current URL to file.
# Self-heals: if Cloudflare reaps the quick tunnel ("Tunnel not found"), kill
# cloudflared so it exits and systemd (Restart=always) relaunches a fresh one.
LOG="$HOME/.decepticon/cf_tunnel.log"
URLF="$HOME/.decepticon/tunnel_url.txt"
: > "$LOG"
"$HOME/.local/bin/cloudflared" tunnel --url http://127.0.0.1:4001 \
    --protocol http2 --no-autoupdate > "$LOG" 2>&1 &
CF=$!

# Capture the public URL once it appears.
for _ in $(seq 1 40); do
    u=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" | head -1)
    [ -n "$u" ] && { echo "$u" > "$URLF"; break; }
    sleep 1
done

# Health monitor: a reaped/expired quick tunnel logs "Unauthorized: Tunnel not
# found" and then loops retrying a dead ID forever. Detect that and kill the
# process so the unit restarts clean with a brand-new URL.
(
  while kill -0 "$CF" 2>/dev/null; do
    if grep -q "Unauthorized: Tunnel not found" "$LOG"; then
      kill "$CF" 2>/dev/null
      break
    fi
    sleep 15
  done
) &

wait "$CF"
