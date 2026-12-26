#!/usr/bin/env bash
# Host-side safe updater for WebPyMoney (watches data/updater/trigger.json).
# Runs on the Docker host so the container never needs access to docker.sock.
#
# Usage:
#   ./scripts/host_updater.sh           # One-shot check & apply if triggered
#   ./scripts/host_updater.sh --daemon  # Continuous watcher (for systemd service)

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UPDATER_DIR="${WEBPYMONEY_UPDATER_DIR:-${PROJECT_DIR}/data/updater}"
TRIGGER_FILE="${UPDATER_DIR}/trigger.json"
STATUS_FILE="${UPDATER_DIR}/status.json"
HEARTBEAT_FILE="${UPDATER_DIR}/runner_heartbeat.json"
LOCK_FILE="${UPDATER_DIR}/runner.lock"
LOG_FILE="${UPDATER_DIR}/updater.log"

mkdir -p "${UPDATER_DIR}"

write_heartbeat() {
  local now_iso
  now_iso="$(date '+%Y-%m-%dT%H:%M:%S')"
  printf '{"ts": "%s", "pid": %d}\n' "${now_iso}" "$$" > "${HEARTBEAT_FILE}.tmp"
  mv -f "${HEARTBEAT_FILE}.tmp" "${HEARTBEAT_FILE}"
}

write_status() {
  local state="$1"
  local msg="$2"
  local started="${3:-}"
  local finished="${4:-}"
  local now_iso
  now_iso="$(date '+%Y-%m-%dT%H:%M:%S')"
  python3 - "$STATUS_FILE" "$state" "$msg" "$started" "$finished" "$now_iso" <<'PY'
import json, os, sys
path, state, msg, started, finished, now_iso = sys.argv[1:7]
payload = {"status": state, "message": msg, "updated_at": now_iso}
if started:
    payload["started_at"] = started
if finished:
    payload["finished_at"] = finished
tmp = f"{path}.tmp.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2)
os.replace(tmp, path)
PY
}

run_update_once() {
  if [ ! -f "${TRIGGER_FILE}" ]; then
    return 0
  fi

  exec 9>"${LOCK_FILE}"
  if ! flock -n 9; then
    return 0
  fi

  local started_at
  started_at="$(date '+%Y-%m-%dT%H:%M:%S')"
  write_status "running" "Mise à jour en cours (git pull + docker compose)…" "${started_at}" ""

  {
    echo "=== [${started_at}] Démarrage mise à jour WebPyMoney ==="
    cd "${PROJECT_DIR}"
    # git pull --ff-only préserve les fichiers locaux non suivis (.agents/, AGENTS.md, patch_pymoney.py, *.bak)
    git pull --ff-only origin main
    docker compose up -d --build
  } > "${LOG_FILE}" 2>&1
  local rc=$?

  local finished_at
  finished_at="$(date '+%Y-%m-%dT%H:%M:%S')"
  rm -f "${TRIGGER_FILE}"

  if [ "${rc}" -eq 0 ]; then
    echo "=== [${finished_at}] Mise à jour terminée avec succès ===" >> "${LOG_FILE}"
    write_status "ok" "Mise à jour appliquée avec succès." "${started_at}" "${finished_at}"
  else
    echo "=== [${finished_at}] Échec de la mise à jour (code ${rc}) ===" >> "${LOG_FILE}"
    write_status "error" "Échec de la mise à jour (code ${rc}). Consultez les logs." "${started_at}" "${finished_at}"
  fi

  flock -u 9 || true
}

if [ "${1:-}" = "--daemon" ]; then
  last_hb=0
  while true; do
    now_epoch="$(date +%s)"
    if [ $((now_epoch - last_hb)) -ge 30 ]; then
      write_heartbeat
      last_hb="${now_epoch}"
    fi
    if [ -f "${TRIGGER_FILE}" ]; then
      run_update_once || true
      write_heartbeat
    fi
    sleep 3
  done
else
  write_heartbeat
  run_update_once
fi
