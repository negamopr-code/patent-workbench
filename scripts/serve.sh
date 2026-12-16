#!/bin/sh
# Build + (re)deploy the Patent Workbench container on host port 8099.
# Works both from the host and from inside the claude dev container (docker
# socket is mounted; the build context is streamed by the docker CLI, while the
# -v bind mounts below are HOST paths resolved by the daemon).
#
# NLM profile lives in the NAMED VOLUME `nlm-profile` (NOT a host bind): on this
# Docker-Desktop-on-WSL2 host, /root/... bind paths materialize as
# docker-desktop-bind-mounts dirs that are WIPED on Docker Desktop/host restarts
# (bit 2026-08-06: mega-screen round 13 died on a root-owned empty profile).
# Named volumes survive those restarts (patent-bench-data proved it same day).
# First-time seed / cookie refresh: scripts/reseed-nlm-profile.sh.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

docker build -f "$ROOT/deploy/Dockerfile" -t patent-bench "$ROOT"
# Never kill a running 🔎 Claude prior-art search (2026-12-16: a redeploy killed the
# user's run mid-way — tokens spent, nothing added). FORCE=1 overrides.
if [ "${FORCE:-0}" != 1 ] && docker ps -q --filter name=^patent-bench$ | grep -q .; then
  busy=$(docker exec patent-bench python3 -c "
import json,urllib.request as u
tabs=json.load(u.urlopen('http://127.0.0.1:8000/api/tabs'))
tabs=tabs.get('tabs',tabs) if isinstance(tabs,dict) else tabs
print(' '.join(str(t['id']) for t in tabs
  if json.load(u.urlopen(f\"http://127.0.0.1:8000/api/tabs/{t['id']}/claude-search/status\")).get('running')))
" 2>/dev/null || true)
  if [ -n "$busy" ]; then
    echo "REFUSING to redeploy: 🔎 Claude search running on tab(s) $busy — wait, or FORCE=1" >&2
    exit 3
  fi
fi
docker rm -f patent-bench 2>/dev/null || true
docker network create nlm-net 2>/dev/null || true   # shared with nlm-slot-manager (watchdog reaches us without the Windows relay)
docker run -d --name patent-bench --restart unless-stopped -p 8099:8000 --network nlm-net \
  -e WEB_CONCURRENCY="${WEB_CONCURRENCY:-1}" \
  -e PB_AUTO_FIGURES="${PB_AUTO_FIGURES:-0}" \
  -e PB_REDUCE_TIMEOUT="${PB_REDUCE_TIMEOUT:-1800}" \
  -e NLM_QUERY_TIMEOUT="${NLM_QUERY_TIMEOUT:-600}" \
  -v patent-bench-data:/data \
  -v /root/.claude:/seed:ro \
  -v /root/.claude/skills:/skills-rw \
  -v nlm-profile:/home/app/.notebooklm-mcp-cli \
  patent-bench

echo "Patent Workbench: http://localhost:8099/"
