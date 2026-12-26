"""Application version and safe non-blocking update checker for WebPyMoney."""

from __future__ import annotations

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
UPDATE_COMMAND = "git pull && docker compose up -d --build"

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
