"""Application version and safe non-blocking update checker for WebPyMoney."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any

import requests

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_FILE = os.path.join(APP_ROOT, "VERSION")
CHANGELOG_FILE = os.path.join(APP_ROOT, "CHANGELOG.md")

GITHUB_REPO = "billouetaudrey/webpymoney"
REMOTE_VERSION_URL = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/VERSION"
REMOTE_TAGS_URL = f"https://api.github.com/repos/{GITHUB_REPO}/tags?per_page=1"
REPO_URL = f"https://github.com/{GITHUB_REPO}"
UPDATE_COMMAND = "git pull --ff-only origin main && docker compose up -d --build"

CACHE_TTL_SECONDS = 900  # 15 minutes
_CACHE_LOCK = threading.Lock()
_CACHE_DATA: dict[str, Any] | None = None
_CACHE_TS: float = 0.0


def get_app_version() -> str:
    """Return the current application version string from VERSION (or CHANGELOG fallback)."""
    try:
        if os.path.isfile(VERSION_FILE):
            with open(VERSION_FILE, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
                if raw:
                    return raw.lstrip("vV")
    except OSError:
        pass

    try:
        if os.path.isfile(CHANGELOG_FILE):
            with open(CHANGELOG_FILE, "r", encoding="utf-8") as fh:
                for line in fh:
                    m = re.match(r"^##\s+\[(\d+\.\d+\.\d+)\]", line.strip())
                    if m:
                        return m.group(1)
    except OSError:
        pass

    return "0.0.0"


def parse_semver(version_str: str) -> tuple[int, ...]:
    """Parse a semantic version string into an integer tuple for safe comparison."""
    clean = str(version_str or "").strip().lstrip("vV")
    parts = re.findall(r"\d+", clean.split("-", 1)[0])
    if not parts:
        return (0,)
    return tuple(int(p) for p in parts[:4])


def _fetch_remote_version(timeout: float = 4.0) -> str:
    """Fetch latest version from GitHub raw VERSION file, falling back to latest tag."""
    resp = requests.get(
        REMOTE_VERSION_URL,
        timeout=timeout,
        headers={"Accept": "text/plain", "User-Agent": "WebPyMoney-Updater"},
    )
    if resp.status_code == 200:
        candidate = resp.text.strip().lstrip("vV")
        if re.match(r"^\d+\.\d+\.\d+", candidate):
            return candidate

    tag_resp = requests.get(
        REMOTE_TAGS_URL,
        timeout=timeout,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "WebPyMoney-Updater"},
    )
    if tag_resp.status_code == 200:
        tags = tag_resp.json()
        if isinstance(tags, list) and tags:
            name = str(tags[0].get("name") or "").strip().lstrip("vV")
            if re.match(r"^\d+\.\d+\.\d+", name):
                return name

    raise RuntimeError(f"Impossible de lire la version distante (HTTP {resp.status_code}).")


def check_for_updates(force: bool = False, timeout: float = 4.0) -> dict[str, Any]:
    """Check GitHub for a newer WebPyMoney version using a short-lived in-memory cache."""
    global _CACHE_DATA, _CACHE_TS

    now = time.monotonic()
    with _CACHE_LOCK:
        if not force and _CACHE_DATA is not None and (now - _CACHE_TS) < CACHE_TTL_SECONDS:
            return dict(_CACHE_DATA)

    current_version = get_app_version()
    checked_at = datetime.now().strftime("%d/%m/%Y %H:%M")

    result: dict[str, Any] = {
        "ok": True,
        "current_version": current_version,
        "latest_version": current_version,
        "update_available": False,
        "status": "up_to_date",
        "error": None,
        "checked_at": checked_at,
        "update_command": UPDATE_COMMAND,
        "repo_url": REPO_URL,
    }

    try:
        latest_version = _fetch_remote_version(timeout=timeout)
        result["latest_version"] = latest_version
        if parse_semver(latest_version) > parse_semver(current_version):
            result["update_available"] = True
            result["status"] = "update_available"
    except Exception as exc:
        result["ok"] = False
        result["status"] = "error"
        result["error"] = str(exc)

    with _CACHE_LOCK:
        _CACHE_DATA = dict(result)
        _CACHE_TS = time.monotonic()

    return result


def get_updater_dir(db_path: str | None = None) -> str:
    """Return the shared directory used for host-side update triggers and status."""
    env_dir = str(os.environ.get("WEBPYMONEY_UPDATER_DIR") or "").strip()
    if env_dir:
        return env_dir
    if db_path:
        return os.path.join(os.path.dirname(os.path.abspath(db_path)), "updater")
    return os.path.join(APP_ROOT, "data", "updater")


def _read_json_safe(path: str) -> dict[str, Any] | None:
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        pass
    return None


def _write_json_atomic(path: str, payload: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _read_log_tail(log_path: str, max_lines: int = 35) -> list[str]:
    try:
        if not os.path.isfile(log_path):
            return []
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip("\r\n") for ln in fh]
        return lines[-max_lines:]
    except OSError:
        return []


def get_update_apply_status(db_path: str | None = None) -> dict[str, Any]:
    """Return current host-updater status, availability, and recent log lines."""
    udir = get_updater_dir(db_path)
    status_data = _read_json_safe(os.path.join(udir, "status.json")) or {}
    trigger_data = _read_json_safe(os.path.join(udir, "trigger.json"))
    hb_data = _read_json_safe(os.path.join(udir, "runner_heartbeat.json"))
    log_tail = _read_log_tail(os.path.join(udir, "updater.log"))

    status = str(status_data.get("status") or "idle")
    if status not in ("idle", "pending", "running", "ok", "error"):
        status = "idle"

    runner_available = False
    if hb_data and hb_data.get("ts"):
        try:
            hb_dt = datetime.fromisoformat(str(hb_data["ts"])[:19])
            if (datetime.now() - hb_dt).total_seconds() <= 180:
                runner_available = True
        except ValueError:
            pass
    if status == "running":
        runner_available = True

    runner_timed_out = False
    if trigger_data and status == "pending" and trigger_data.get("requested_at"):
        try:
            req_dt = datetime.fromisoformat(str(trigger_data["requested_at"])[:19])
            if (datetime.now() - req_dt).total_seconds() > 12:
                runner_timed_out = True
        except ValueError:
            pass

    return {
        "ok": status != "error",
        "status": status,
        "message": str(status_data.get("message") or ""),
        "target_version": status_data.get("target_version") or (trigger_data or {}).get("target_version"),
        "requested_at": status_data.get("requested_at") or (trigger_data or {}).get("requested_at"),
        "started_at": status_data.get("started_at"),
        "finished_at": status_data.get("finished_at"),
        "runner_available": runner_available,
        "runner_timed_out": runner_timed_out,
        "log_tail": log_tail,
        "update_command": UPDATE_COMMAND,
    }


def request_update_apply(
    db_path: str | None = None,
    force: bool = False,
) -> tuple[dict[str, Any], int]:
    """Queue a host-side update request via shared trigger file with anti-duplicate guard."""
    udir = get_updater_dir(db_path)
    current_state = get_update_apply_status(db_path)
    if current_state["status"] in ("pending", "running") and not current_state.get("runner_timed_out"):
        return (
            {
                **current_state,
                "ok": False,
                "error": "Une mise à jour est déjà en cours ou en attente.",
            },
            409,
        )

    check = check_for_updates(force=True)
    if not force and not check.get("update_available"):
        return (
            {
                **current_state,
                "ok": False,
                "error": "Aucune nouvelle version disponible.",
            },
            400,
        )

    now_iso = datetime.now().isoformat(timespec="seconds")
    target_ver = str(check.get("latest_version") or get_app_version())
    trigger_payload = {
        "requested_at": now_iso,
        "current_version": get_app_version(),
        "target_version": target_ver,
    }
    status_payload = {
        "status": "pending",
        "message": "Demande transmise au runner hôte…",
        "requested_at": now_iso,
        "target_version": target_ver,
    }
    _write_json_atomic(os.path.join(udir, "trigger.json"), trigger_payload)
    _write_json_atomic(os.path.join(udir, "status.json"), status_payload)
    return get_update_apply_status(db_path), 202
