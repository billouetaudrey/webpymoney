"""Woob banking synchronization and DSP2 / SécuriPass renewal service."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from dotenv import load_dotenv
from woob.capabilities.bank import CapBank
from woob.core import Woob
from woob.core.backendscfg import BackendAlreadyExists, BackendsConfig
from woob.exceptions import (
    ActionNeeded,
    AppValidation,
    AppValidationCancelled,
    AppValidationExpired,
    BrowserIncorrectPassword,
    BrowserQuestion,
    DecoupledValidation,
    NeedInteractiveFor2FA,
)
from woob.tools.backend import Module
from woob.tools.storage import StandardStorage

from database import DEFAULT_DB_PATH, db_session, detect_cross_account_transfers
from services.reconciliation import process_imported_bank_transaction

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"), override=False)

# Woob modules like Credit Agricole (`cragr`) emit ephemeral random UUID4s in `tr.id` on every session.
_UUID_FITID_RE = re.compile(
    r"^(?:pending_)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_woob_sync_lock = threading.Lock()

CA_REGIONAL_WEBSITES: list[tuple[str, str]] = [
    ("www.ca-norddefrance.fr", "Nord de France (www.ca-norddefrance.fr)"),
    ("www.ca-alpesprovence.fr", "Alpes Provence (www.ca-alpesprovence.fr)"),
    ("www.ca-alsace-vosges.fr", "Alsace-Vosges (www.ca-alsace-vosges.fr)"),
    ("www.ca-anjou-maine.fr", "Anjou Maine (www.ca-anjou-maine.fr)"),
    ("www.ca-aquitaine.fr", "Aquitaine (www.ca-aquitaine.fr)"),
    ("www.ca-atlantique-vendee.fr", "Atlantique Vendée (www.ca-atlantique-vendee.fr)"),
    ("www.ca-briepicardie.fr", "Brie Picardie (www.ca-briepicardie.fr)"),
    ("www.ca-cb.fr", "Champagne Bourgogne (www.ca-cb.fr)"),
    ("www.ca-centrefrance.fr", "Centre France (www.ca-centrefrance.fr)"),
    ("www.ca-centreloire.fr", "Centre Loire (www.ca-centreloire.fr)"),
    ("www.ca-centreouest.fr", "Centre Ouest (www.ca-centreouest.fr)"),
    ("www.ca-centrest.fr", "Centre Est (www.ca-centrest.fr)"),
    ("www.ca-charente-perigord.fr", "Charente Périgord (www.ca-charente-perigord.fr)"),
    ("www.ca-cmds.fr", "Charente-Maritime Deux-Sèvres (www.ca-cmds.fr)"),
    ("www.ca-corse.fr", "Corse (www.ca-corse.fr)"),
    ("www.ca-cotesdarmor.fr", "Côtes d'Armor (www.ca-cotesdarmor.fr)"),
    ("www.ca-des-savoie.fr", "Des Savoie (www.ca-des-savoie.fr)"),
    ("www.ca-finistere.fr", "Finistère (www.ca-finistere.fr)"),
    ("www.ca-franchecomte.fr", "Franche-Comté (www.ca-franchecomte.fr)"),
    ("www.ca-guadeloupe.fr", "Guadeloupe (www.ca-guadeloupe.fr)"),
    ("www.ca-illeetvilaine.fr", "Ille-et-Vilaine (www.ca-illeetvilaine.fr)"),
    ("www.ca-languedoc.fr", "Languedoc (www.ca-languedoc.fr)"),
    ("www.ca-loirehauteloire.fr", "Loire Haute-Loire (www.ca-loirehauteloire.fr)"),
    ("www.ca-lorraine.fr", "Lorraine (www.ca-lorraine.fr)"),
    ("www.ca-martinique.fr", "Martinique Guyane (www.ca-martinique.fr)"),
    ("www.ca-morbihan.fr", "Morbihan (www.ca-morbihan.fr)"),
    ("www.ca-nmp.fr", "Nord Midi-Pyrénées (www.ca-nmp.fr)"),
    ("www.ca-nord-est.fr", "Nord Est (www.ca-nord-est.fr)"),
    ("www.ca-normandie-seine.fr", "Normandie Seine (www.ca-normandie-seine.fr)"),
    ("www.ca-normandie.fr", "Normandie (www.ca-normandie.fr)"),
    ("www.ca-paris.fr", "Île-de-France (www.ca-paris.fr)"),
    ("www.ca-pca.fr", "Provence Côte d'Azur (www.ca-pca.fr)"),
    ("www.ca-pyrenees-gascogne.fr", "Pyrénées Gascogne (www.ca-pyrenees-gascogne.fr)"),
    ("www.ca-reunion.fr", "La Réunion (www.ca-reunion.fr)"),
    ("www.ca-sudmed.fr", "Sud Méditerranée (www.ca-sudmed.fr)"),
    ("www.ca-sudrhonealpes.fr", "Sud Rhône Alpes (www.ca-sudrhonealpes.fr)"),
    ("www.ca-toulouse31.fr", "Toulouse 31 (www.ca-toulouse31.fr)"),
    ("www.ca-tourainepoitou.fr", "Touraine Poitou (www.ca-tourainepoitou.fr)"),
    ("www.ca-valdefrance.fr", "Val de France (www.ca-valdefrance.fr)"),
]

FRENCH_BANK_CATALOG: list[tuple[str, str]] = [
    ("cragr", "Crédit Agricole"),
    ("boursorama", "BoursoBank"),
    ("bp", "La Banque Postale"),
    ("caissedepargne", "Caisse d'Épargne"),
    ("creditmutuel", "Crédit Mutuel"),
    ("cic", "CIC"),
    ("bnporibas", "BNP Paribas"),
    ("societegenerale", "Société Générale"),
    ("fortuneo", "Fortuneo"),
    ("lcl", "LCL"),
    ("hellobank", "Hello Bank"),
]
BANK_LABELS: dict[str, str] = dict(FRENCH_BANK_CATALOG)

_woob_update_lock = threading.Lock()

_AUTH_EXCEPTIONS = (
    AppValidation,
    DecoupledValidation,
    AppValidationCancelled,
    AppValidationExpired,
    BrowserQuestion,
    BrowserIncorrectPassword,
    ActionNeeded,
    NeedInteractiveFor2FA,
)


@dataclass
class WoobSyncResult:
    """Result summary of a Woob bank synchronization run."""

    status: str = "ok"  # 'ok' | 'expired' | 'error'
    imported_count: int = 0
    reconciled_count: int = 0
    advanced_recurring_count: int = 0
    skipped_count: int = 0
    accounts_synced: int = 0
    discovered_accounts: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""
    min_consent_days_left: int | None = None
    expired_backends: list[str] = field(default_factory=list)
    added_count: int = 0
    added_transactions: list[dict[str, Any]] = field(default_factory=list)
    synced_at: str = ""
    alerts: list[str] = field(default_factory=list)


def _format_sync_summary(
    imported_count: int,
    reconciled_count: int,
    advanced_recurring_count: int,
    skipped_count: int,
) -> str:
    """Format a concise French summary of imported, reconciled, and skipped items."""
    parts = [f"{imported_count} nouvelle(s) opération(s)"]
    if reconciled_count:
        parts.append(f"{reconciled_count} rapprochée(s)/fusionnée(s)")
    if advanced_recurring_count:
        parts.append(f"{advanced_recurring_count} mensualité(s) avancée(s)")
    parts.append(f"{skipped_count} ignorée(s)")
    return ", ".join(parts)


def get_woob_workdir() -> str:
    """Return local isolated Woob working directory (default ./woob_data)."""
    workdir = os.environ.get("WOOB_WORKDIR") or os.path.join(PROJECT_ROOT, "woob_data")
    os.makedirs(workdir, exist_ok=True)
    return workdir


def create_woob_client() -> Woob:
    """Instantiate a Woob client isolated in ./woob_data with persistent cookie/session storage."""
    workdir = get_woob_workdir()
    storage_path = os.path.join(workdir, "storage.yml")
    return Woob(
        workdir=workdir,
        datadir=workdir,
        storage=StandardStorage(storage_path),
    )


def _backends_file_path() -> str:
    return os.path.join(get_woob_workdir(), "backends")


def _discovered_cache_path() -> str:
    return os.path.join(get_woob_workdir(), "discovered_accounts.json")


def save_discovered_accounts(
    accounts: list[dict[str, Any]],
    replace_backends: set[str] | None = None,
) -> None:
    """Persist discovered Woob accounts to ./woob_data/discovered_accounts.json, merging across backends."""
    path = _discovered_cache_path()
    merged: list[dict[str, Any]] = []
    if replace_backends is not None:
        existing = load_discovered_accounts()
        for item in existing:
            if item.get("backend_name") not in replace_backends:
                merged.append(item)
    merged.extend(accounts)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, ensure_ascii=False, indent=2)


def load_discovered_accounts() -> list[dict[str, Any]]:
    """Load cached Woob accounts discovered during pairing/renewal."""
    path = _discovered_cache_path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _normalize_cragr_website(website: str) -> str:
    """Normalize Crédit Agricole regional domain to the format expected by Woob cragr (www.ca-*.fr)."""
    val = (website or "").strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
    if val.startswith("www.credit-agricole.fr/ca-"):
        slug = val.split("www.credit-agricole.fr/", 1)[1]
        return f"www.{slug}.fr"
    if val.startswith("credit-agricole.fr/ca-"):
        slug = val.split("credit-agricole.fr/", 1)[1]
        return f"www.{slug}.fr"
    return (website or "").strip()


def _next_backend_name(cfg: BackendsConfig, module_name: str) -> str:
    """Generate the next unique backend section name (e.g., cragr_1, boursorama_1)."""
    existing = {bname for bname, _, _ in cfg.iter_backends()}
    idx = 1
    while f"{module_name}_{idx}" in existing:
        idx += 1
    return f"{module_name}_{idx}"


def configure_bank_backend(
    module_name: str,
    login: str,
    password: str,
    website: str = "",
    backend_name: str | None = None,
) -> str:
    """Configure or update any French bank backend in ./woob_data/backends (0600)."""
    mod_clean = re.sub(r"[^a-zA-Z0-9_]", "", (module_name or "").strip().lower())
    login_clean = (login or "").strip()
    password_clean = (password or "").strip()
    if not mod_clean:
        raise ValueError("Nom du module Woob requis (ex. cragr, boursorama, bp...).")
    if not login_clean or not password_clean:
        raise ValueError("Identifiant et mot de passe / code personnel requis.")

    params: dict[str, str] = {
        "login": login_clean,
        "password": password_clean,
    }
    if mod_clean == "cragr":
        website_clean = _normalize_cragr_website(website)
        if not website_clean:
            raise ValueError("Caisse régionale Crédit Agricole requise.")
        params["website"] = website_clean
    elif (website or "").strip():
        params["website"] = website.strip()

    backends_path = _backends_file_path()
    cfg = BackendsConfig(backends_path)
    target_name = re.sub(r"[^a-zA-Z0-9_-]", "", (backend_name or "").strip())
    if not target_name:
        target_name = _next_backend_name(cfg, mod_clean)

    try:
        cfg.remove_backend(target_name)
    except Exception:
        pass

    cfg.add_backend(target_name, mod_clean, params)
    if os.path.exists(backends_path):
        os.chmod(backends_path, 0o600)
    return target_name


def configure_cragr_backend(
    website: str,
    login: str,
    password: str,
    backend_name: str = "cragr",
) -> str:
    """Configure or update the Crédit Agricole (cragr) backend in ./woob_data/backends (0600)."""
    return configure_bank_backend(
        module_name="cragr",
        login=login,
        password=password,
        website=website,
        backend_name=backend_name,
    )


def remove_bank_backend(backend_name: str) -> bool:
    """Delete a configured backend section from ./woob_data/backends."""
    backends_path = _backends_file_path()
    if not os.path.exists(backends_path):
        return False
    cfg = BackendsConfig(backends_path)
    removed = cfg.remove_backend(backend_name)
    if removed and os.path.exists(backends_path):
        os.chmod(backends_path, 0o600)
    discovered = [a for a in load_discovered_accounts() if a.get("backend_name") != backend_name]
    save_discovered_accounts(discovered, replace_backends=None)
    return removed


def list_configured_backends() -> list[dict[str, Any]]:
    """List all configured bank backends without exposing passwords."""
    ensure_backend_from_env()
    backends_path = _backends_file_path()
    if not os.path.exists(backends_path):
        return []
    try:
        cfg = BackendsConfig(backends_path)
        items = list(cfg.iter_backends())
    except PermissionError:
        return []

    res: list[dict[str, Any]] = []
    for bname, mod_name, params in items:
        res.append(
            {
                "backend_name": bname,
                "module": mod_name,
                "bank_label": BANK_LABELS.get(mod_name, mod_name.upper()),
                "website": params.get("website", ""),
                "login": params.get("login", ""),
            }
        )
    return res


def ensure_backend_from_env() -> bool:
    """If .env defines CA_WEBSITE/CA_LOGIN/CA_PASSWORD and no backend exists, configure it."""
    load_dotenv(os.path.join(PROJECT_ROOT, ".env"), override=False)
    backends_path = _backends_file_path()
    if os.path.exists(backends_path):
        try:
            cfg = BackendsConfig(backends_path)
            existing = list(cfg.iter_backends())
            if existing:
                for bname, mod_name, params in existing:
                    if mod_name == "cragr" and params.get("website"):
                        norm_site = _normalize_cragr_website(params["website"])
                        if norm_site != params["website"]:
                            cfg.edit_backend(
                                bname,
                                {
                                    "website": norm_site,
                                    "login": params.get("login", ""),
                                    "password": params.get("password", ""),
                                },
                            )
                            os.chmod(backends_path, 0o600)
                return True
        except PermissionError:
            return False

    website = (os.environ.get("CA_WEBSITE") or "").strip()
    login = (os.environ.get("CA_LOGIN") or "").strip()
    password = (os.environ.get("CA_PASSWORD") or "").strip()
    if website and login and password:
        configure_cragr_backend(website, login, password)
        return True
    return False


def get_backend_config_status() -> dict[str, Any]:
    """Return non-sensitive metadata about configured Woob bank backends."""
    backends = list_configured_backends()
    if not backends:
        return {
            "configured": False,
            "count": 0,
            "backends": [],
            "backend_name": "",
            "module": "cragr",
            "website": CA_REGIONAL_WEBSITES[0][0],
            "login": "",
        }
    first = backends[0]
    return {
        "configured": True,
        "count": len(backends),
        "backends": backends,
        "backend_name": first["backend_name"],
        "module": first["module"],
        "website": first["website"],
        "login": first["login"],
    }


def update_woob_modules(
    woob: Woob | None = None,
    modules: list[str] | set[str] | None = None,
) -> list[str]:
    """Update Woob repository definitions and install/refresh configured bank modules."""
    client = woob or create_woob_client()
    client.update()
    target_mods: set[str] = {b["module"] for b in list_configured_backends() if b.get("module")}
    if modules:
        target_mods.update(m for m in modules if m)
    if not target_mods:
        target_mods.add("cragr")

    installed: list[str] = []
    for mod_name in sorted(target_mods):
        minfo = client.repositories.get_module_info(mod_name)
        if minfo and not minfo.is_installed():
            client.repositories.install(minfo)
            installed.append(mod_name)
    return installed


def get_woob_version() -> str:
    """Return the installed Woob Python package version string."""
    try:
        return importlib.metadata.version("woob")
    except Exception:
        try:
            import woob as woob_pkg
            return str(getattr(woob_pkg, "__version__", "inconnue"))
        except Exception:
            return "inconnue"


def run_woob_maintenance_update(run_pip_upgrade: bool = True) -> dict[str, Any]:
    """Upgrade the woob Python package (if permitted) and update Woob modules in ./woob_data."""
    version_before = get_woob_version()
    if not _woob_update_lock.acquire(blocking=False):
        return {
            "ok": False,
            "status": "busy",
            "version": version_before,
            "version_before": version_before,
            "version_after": version_before,
            "log": "Une mise à jour Woob est déjà en cours. Veuillez patienter.",
        }

    logs: list[str] = []
    modules_ok = False
    try:
        logs.append(f"Version actuelle de Woob : {version_before}")
        logs.append(f"Répertoire Woob (WOOB_WORKDIR) : {get_woob_workdir()}")

        if run_pip_upgrade:
            logs.append("--- 1/2 Mise à jour du paquet Python woob (pip install --upgrade woob) ---")
            try:
                pip_res = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--upgrade", "woob"],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if pip_res.stdout:
                    logs.append(pip_res.stdout.strip())
                if pip_res.stderr:
                    logs.append(pip_res.stderr.strip())
                if pip_res.returncode == 0:
                    logs.append("Mise à jour pip terminée.")
                else:
                    logs.append(
                        f"Avertissement pip (code {pip_res.returncode}) : mise à jour paquet ignorée ou permissions limitées."
                    )
            except Exception as exc:
                logs.append(f"Avertissement pip : impossible de mettre à jour le paquet ({exc}).")
        else:
            logs.append("--- 1/2 Mise à jour pip ignorée (--skip-pip) ---")

        logs.append("--- 2/2 Mise à jour des dépôts et modules Woob ---")
        try:
            client = create_woob_client()
            installed_mods = update_woob_modules(client)
            logs.append("Dépôts Woob mis à jour via Python API (Woob.update()).")
            if installed_mods:
                logs.append(f"Modules installés : {', '.join(installed_mods)}")
            modules_ok = True
        except Exception as exc:
            logs.append(f"Échec API Python ({exc}), repli sur CLI `woob update`...")
            env = {**os.environ, "WOOB_WORKDIR": get_woob_workdir()}
            try:
                cli_res = subprocess.run(
                    ["woob", "update"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if cli_res.stdout:
                    logs.append(cli_res.stdout.strip())
                if cli_res.stderr:
                    logs.append(cli_res.stderr.strip())
                modules_ok = cli_res.returncode == 0
            except Exception as cli_exc:
                logs.append(f"Erreur CLI `woob update` : {cli_exc}")
                modules_ok = False

        version_after = version_before
        try:
            ver_res = subprocess.run(
                [sys.executable, "-c", "import importlib.metadata; print(importlib.metadata.version('woob'))"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if ver_res.returncode == 0 and ver_res.stdout.strip():
                version_after = ver_res.stdout.strip()
        except Exception:
            pass

        logs.append(f"Version après mise à jour : {version_after}")
        return {
            "ok": modules_ok,
            "status": "ok" if modules_ok else "error",
            "version": version_after,
            "version_before": version_before,
            "version_after": version_after,
            "log": "\n".join(logs),
        }
    finally:
        _woob_update_lock.release()


def _normalize_woob_date(raw_date: Any) -> str:
    """Convert Woob transaction date/datetime into ISO YYYY-MM-DD string."""
    if isinstance(raw_date, datetime):
        return raw_date.strftime("%Y-%m-%d")
    if isinstance(raw_date, date):
        return raw_date.strftime("%Y-%m-%d")
    if raw_date:
        text = str(raw_date).strip()[:10]
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return text
    return date.today().isoformat()


def _extract_woob_account_id(acc: Any) -> str:
    """Prefer IBAN when available, otherwise fallback to Woob account ID."""
    iban = str(getattr(acc, "iban", "") or "").strip()
    acc_id = str(getattr(acc, "id", "") or "").strip()
    return iban or acc_id


def _serialize_woob_account(acc: Any, backend_name: str) -> dict[str, Any]:
    """Convert a Woob Account object into a JSON-serializable summary dict."""
    woob_id = _extract_woob_account_id(acc)
    raw_id = str(getattr(acc, "id", "") or "").strip()
    iban = str(getattr(acc, "iban", "") or "").strip()
    bal = getattr(acc, "balance", None)
    try:
        balance_val = round(float(bal), 2) if bal is not None else 0.0
    except (TypeError, ValueError):
        balance_val = 0.0

    return {
        "woob_id": woob_id,
        "raw_id": raw_id,
        "iban": iban,
        "label": str(getattr(acc, "label", "") or woob_id),
        "number": str(getattr(acc, "number", "") or raw_id),
        "balance": balance_val,
        "currency": str(getattr(acc, "currency", "") or "EUR"),
        "backend_name": backend_name,
    }


def _find_linked_local_account(conn: sqlite3.Connection, acc_info: dict[str, Any]) -> sqlite3.Row | None:
    """Find local PyMoney account linked to a Woob account (by IBAN, woob_id, or raw_id)."""
    candidates = [
        val
        for val in (acc_info.get("woob_id"), acc_info.get("iban"), acc_info.get("raw_id"))
        if val
    ]
    for cand in candidates:
        row = conn.execute(
            "SELECT * FROM accounts WHERE woob_account_id = ? AND is_archived = 0",
            (cand,),
        ).fetchone()
        if row:
            return row
    return None


def _normalize_woob_label(text: str) -> str:
    """Collapse variable banking whitespace so deterministic FITIDs stay stable across syncs."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _build_woob_fitid(
    woob_account_id: str,
    tr: Any,
    tx_date: str,
    amount: float,
    raw_label: str,
    occurrence: int = 1,
) -> str:
    """Build deterministic FITID ignoring ephemeral UUIDv4 IDs emitted by modules like cragr."""
    tr_id = str(getattr(tr, "id", "") or "").strip()
    if tr_id and not _UUID_FITID_RE.match(tr_id):
        return tr_id if occurrence <= 1 else f"{tr_id}#{occurrence}"

    norm_label = _normalize_woob_label(raw_label)
    base_payload = f"{woob_account_id}|{tx_date}|{amount:.2f}|{norm_label}"
    payload = base_payload if occurrence <= 1 else f"{base_payload}#{occurrence}"
    return "woob_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _migrate_legacy_uuid_fitid(
    conn: sqlite3.Connection,
    local_id: int,
    tx_date_str: str,
    amount: float,
    payee: str,
    raw_label: str,
    deterministic_fitid: str,
    is_coming: bool,
    consumed_ids: set[int],
) -> None:
    """Upgrade an existing ephemeral UUID FITID in DB to its deterministic FITID cleanly."""
    target_fitid = (
        f"pending_{deterministic_fitid}"
        if (is_coming and not deterministic_fitid.startswith("pending_"))
        else deterministic_fitid
    )
    already = conn.execute(
        "SELECT id FROM transactions WHERE account_id = ? AND fitid IN (?, ?) LIMIT 1",
        (local_id, target_fitid, deterministic_fitid),
    ).fetchone()
    if already:
        consumed_ids.add(int(already["id"]))
        return

    norm_incoming = _normalize_woob_label(raw_label or payee).lower()
    norm_payee = _normalize_woob_label(payee).lower()
    candidates = conn.execute(
        """
        SELECT id, date, payee, memo, fitid
        FROM transactions
        WHERE account_id = ?
          AND date = ?
          AND ABS(amount - ?) < 0.005
          AND fitid IS NOT NULL
          AND fitid != ''
        ORDER BY id ASC
        """,
        (local_id, tx_date_str, amount),
    ).fetchall()

    for cand in candidates:
        cid = int(cand["id"])
        if cid in consumed_ids:
            continue
        c_fitid = str(cand["fitid"] or "").strip()
        if not _UUID_FITID_RE.match(c_fitid):
            continue
        if is_coming and not c_fitid.startswith("pending_"):
            continue
        if (not is_coming) and c_fitid.startswith("pending_"):
            continue

        c_memo = _normalize_woob_label(cand["memo"] or "").lower()
        c_payee = _normalize_woob_label(cand["payee"] or "").lower()
        if (
            c_memo == norm_incoming
            or c_payee == norm_payee
            or (norm_payee and norm_payee in (c_memo or c_payee))
            or (c_payee and c_payee in norm_incoming)
        ):
            conn.execute("UPDATE transactions SET fitid = ? WHERE id = ?", (target_fitid, cid))
            consumed_ids.add(cid)
            return


def _is_auth_exception(exc: BaseException) -> bool:
    """Check whether an exception (or wrapped Woob CallError) signals 2FA / auth expiration."""
    if isinstance(exc, _AUTH_EXCEPTIONS):
        return True
    errors = getattr(exc, "errors", None)
    if errors:
        for item in errors:
            err = item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else item
            if isinstance(err, _AUTH_EXCEPTIONS):
                return True
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in (
            "appvalidation",
            "securipass",
            "sécuripass",
            "needinteractive",
            "browserquestion",
            "password",
            "actionneeded",
            "authentification",
        )
    )


def _describe_single_exception(err: BaseException) -> str:
    """Format one Woob exception into a non-empty user-facing French diagnostic message."""
    raw = str(err).strip()
    if raw:
        return raw
    if isinstance(err, BrowserIncorrectPassword):
        return (
            "Identifiant ou code personnel refusé par la banque (BrowserIncorrectPassword). "
            "Si vos identifiants sont corrects, connectez-vous une fois sur l'espace client web "
            "de votre banque pour lever un éventuel captcha ou blocage temporaire."
        )
    if isinstance(err, AppValidationExpired):
        return "Demande d'authentification forte (SécuriPass) expirée."
    if isinstance(err, AppValidationCancelled):
        return "Demande d'authentification forte (SécuriPass) annulée."
    if isinstance(err, ActionNeeded):
        return "Action requise sur votre espace client bancaire en ligne (validation DSP2 / captcha)."
    if isinstance(err, (AppValidation, DecoupledValidation, NeedInteractiveFor2FA)):
        return "Authentification forte (DSP2 / SécuriPass) requise."
    return f"Erreur bancaire ({type(err).__name__})"


def _extract_error_message(exc: BaseException) -> str:
    """Extract a readable non-empty message from Woob exceptions or CallErrors."""
    errors = getattr(exc, "errors", None)
    if errors:
        msgs = []
        for item in errors:
            err = item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else item
            if isinstance(err, BaseException):
                msgs.append(_describe_single_exception(err))
            elif str(err).strip():
                msgs.append(str(err).strip())
        if msgs:
            return " | ".join(msgs)
    return _describe_single_exception(exc)


def _iter_account_transactions_ordered(backend: Module, acc: Any) -> list[tuple[Any, bool]]:
    """Fetch settled history first, then upcoming (coming) transactions if supported."""
    items: list[tuple[Any, bool]] = [
        (tr, bool(getattr(tr, "coming", False)))
        for tr in backend.iter_history(acc)
    ]
    if hasattr(backend, "iter_coming"):
        try:
            for tr in backend.iter_coming(acc):
                items.append((tr, True))
        except NotImplementedError:
            pass
    return items


def _sync_single_backend(
    conn: sqlite3.Connection,
    backend: Module,
    now_iso: str,
) -> tuple[int, int, int, int, int, list[dict[str, Any]], list[dict[str, Any]]]:
    """Synchronize one loaded Woob backend into SQLite; returns counters, discovered accounts, and added txs."""
    imported = 0
    reconciled = 0
    advanced_recurring = 0
    skipped = 0
    accounts_synced = 0
    discovered: list[dict[str, Any]] = []
    added_transactions: list[dict[str, Any]] = []

    for acc in backend.iter_accounts():
        info = _serialize_woob_account(acc, backend.name)
        discovered.append(info)

        local_acc = _find_linked_local_account(conn, info)
        if not local_acc:
            continue

        local_id = int(local_acc["id"])
        woob_id = info["woob_id"]

        # Clean OFX -> Woob overlap transition check
        has_ofx = bool(
            conn.execute(
                "SELECT 1 FROM transactions WHERE account_id = ? AND source = 'ofx' LIMIT 1",
                (local_id,),
            ).fetchone()
        )
        last_ofx_row = conn.execute(
            "SELECT MAX(date) AS max_dt FROM transactions WHERE account_id = ? AND source = 'ofx'",
            (local_id,),
        ).fetchone()
        last_ofx_date: date | None = None
        ofx_cutoff: date | None = None
        if has_ofx and last_ofx_row and last_ofx_row["max_dt"]:
            last_ofx_date = date.fromisoformat(str(last_ofx_row["max_dt"])[:10])
            ofx_cutoff = last_ofx_date - timedelta(days=3)

        seen_fp_counts: dict[tuple[bool, str, float, str], int] = {}
        consumed_db_ids: set[int] = set()

        for tr, is_coming in _iter_account_transactions_ordered(backend, acc):
            tx_date_str = _normalize_woob_date(getattr(tr, "date", None) or getattr(tr, "rdate", None))
            tx_dt = date.fromisoformat(tx_date_str)
            try:
                amount = round(float(tr.amount), 2)
            except (TypeError, ValueError):
                continue

            raw_label = str(getattr(tr, "raw", "") or getattr(tr, "label", "") or "").strip()
            payee = str(getattr(tr, "label", "") or raw_label or "Opération bancaire").strip()
            memo = "" if raw_label == payee else raw_label

            # Skip settled history strictly older than (last OFX date - 3 days)
            if not is_coming and ofx_cutoff is not None and tx_dt < ofx_cutoff:
                skipped += 1
                continue

            # On the 3-day OFX overlap window, avoid duplicating already-imported/reconciled items
            if (
                not is_coming
                and ofx_cutoff is not None
                and last_ofx_date is not None
                and ofx_cutoff <= tx_dt <= last_ofx_date
            ):
                existing_same = conn.execute(
                    """
                    SELECT id FROM transactions
                    WHERE account_id = ?
                      AND date = ?
                      AND ABS(amount - ?) < 0.01
                      AND (source = 'ofx' OR is_reconciled = 1)
                    LIMIT 1
                    """,
                    (local_id, tx_date_str, amount),
                ).fetchone()
                if existing_same:
                    skipped += 1
                    continue

            fp_key = (is_coming, tx_date_str, amount, _normalize_woob_label(raw_label))
            occ = seen_fp_counts.get(fp_key, 0) + 1
            seen_fp_counts[fp_key] = occ

            fitid = _build_woob_fitid(woob_id, tr, tx_date_str, amount, raw_label, occurrence=occ)
            _migrate_legacy_uuid_fitid(
                conn,
                local_id=local_id,
                tx_date_str=tx_date_str,
                amount=amount,
                payee=payee,
                raw_label=raw_label,
                deterministic_fitid=fitid,
                is_coming=is_coming,
                consumed_ids=consumed_db_ids,
            )
            outcome = process_imported_bank_transaction(
                conn,
                account_id=local_id,
                tx_date_str=tx_date_str,
                amount=amount,
                payee=payee,
                memo=memo,
                fitid=fitid,
                source="woob",
                is_coming=is_coming,
                smart_reconcile=True,
                default_reconciled=1,
            )
            if outcome.action == "imported":
                imported += 1
                added_transactions.append(
                    {
                        "account_id": local_id,
                        "account_name": str(local_acc["name"] or ""),
                        "date": tx_date_str,
                        "payee": outcome.recurring_payee or payee,
                        "amount": amount,
                        "is_reconciled": bool(outcome.is_reconciled),
                        "reconciled_payee": outcome.recurring_payee,
                    }
                )
            elif outcome.action == "reconciled":
                reconciled += 1
                if outcome.recurring_payee:
                    added_transactions.append(
                        {
                            "account_id": local_id,
                            "account_name": str(local_acc["name"] or ""),
                            "date": tx_date_str,
                            "payee": outcome.recurring_payee or payee,
                            "amount": amount,
                            "is_reconciled": True,
                            "reconciled_payee": outcome.recurring_payee,
                        }
                    )
            else:
                skipped += 1
            if outcome.advanced_recurring:
                advanced_recurring += 1

        conn.execute(
            """
            UPDATE accounts
            SET last_synced_at = ?, sync_status = 'ok', sync_error = NULL,
                woob_backend_name = COALESCE(NULLIF(woob_backend_name, ''), ?)
            WHERE id = ?
            """,
            (now_iso, backend.name, local_id),
        )
        accounts_synced += 1

    return imported, reconciled, advanced_recurring, skipped, accounts_synced, discovered, added_transactions


def _sync_loaded_backends(
    conn: sqlite3.Connection,
    backends: list[Module],
) -> WoobSyncResult:
    """Synchronize transactions from already-authenticated Woob backends into SQLite."""
    imported_total = 0
    reconciled_total = 0
    advanced_recurring_total = 0
    skipped_total = 0
    accounts_synced = 0
    discovered: list[dict[str, Any]] = []
    added_transactions_total: list[dict[str, Any]] = []
    expired_backends: list[str] = []
    backend_errors: list[str] = []
    synced_backend_names: set[str] = set()
    now_iso = datetime.now().isoformat(timespec="seconds")

    for backend in backends:
        try:
            imp, rec, adv, skp, cnt, disc, added_txs = _sync_single_backend(conn, backend, now_iso)
            imported_total += imp
            reconciled_total += rec
            advanced_recurring_total += adv
            skipped_total += skp
            accounts_synced += cnt
            discovered.extend(disc)
            added_transactions_total.extend(added_txs)
            synced_backend_names.add(backend.name)
        except Exception as exc:
            err_msg = _extract_error_message(exc)
            is_auth = _is_auth_exception(exc)
            b_status = "expired" if is_auth else "error"
            if is_auth:
                expired_backends.append(backend.name)
            backend_errors.append(f"{backend.name}: {err_msg}")
            conn.execute(
                """
                UPDATE accounts
                SET sync_status = ?, sync_error = ?
                WHERE (woob_backend_name = ? OR (woob_backend_name IS NULL AND woob_account_id IS NOT NULL))
                  AND is_archived = 0
                """,
                (b_status, err_msg, backend.name),
            )

    if accounts_synced > 0:
        detect_cross_account_transfers(conn)

    if discovered:
        save_discovered_accounts(discovered, replace_backends=synced_backend_names)

    # Compute remaining consent days across linked accounts
    days_rows = conn.execute(
        "SELECT consent_expires_at FROM accounts WHERE woob_account_id IS NOT NULL AND is_archived = 0"
    ).fetchall()
    today_dt = date.today()
    min_days: int | None = None
    for row in days_rows:
        if row["consent_expires_at"]:
            try:
                days = (date.fromisoformat(str(row["consent_expires_at"])[:10]) - today_dt).days
                min_days = days if min_days is None else min(min_days, days)
            except ValueError:
                pass

    alerts: list[str] = []
    for b in expired_backends:
        alerts.append(f"Woob ({b}) expiré")
    if min_days is not None and min_days < 7:
        alerts.append(f"Consentement DSP2 expire dans {min_days} jour(s)")

    if backend_errors and accounts_synced == 0:
        return WoobSyncResult(
            status="expired" if expired_backends else "error",
            message=" | ".join(backend_errors),
            min_consent_days_left=min_days,
            expired_backends=expired_backends,
            synced_at=now_iso,
            alerts=alerts,
        )

    summary = _format_sync_summary(
        imported_total,
        reconciled_total,
        advanced_recurring_total,
        skipped_total,
    )
    msg = f"Synchronisation terminée : {summary}."
    if backend_errors:
        msg += f" Avertissement : {' | '.join(backend_errors)}"
    return WoobSyncResult(
        status="expired" if expired_backends else ("error" if backend_errors else "ok"),
        imported_count=imported_total,
        reconciled_count=reconciled_total,
        advanced_recurring_count=advanced_recurring_total,
        skipped_count=skipped_total,
        accounts_synced=accounts_synced,
        discovered_accounts=discovered,
        message=msg,
        min_consent_days_left=min_days,
        expired_backends=expired_backends,
        added_count=imported_total,
        added_transactions=added_transactions_total,
        synced_at=now_iso,
        alerts=alerts,
    )


def sync_all_accounts(db_path: str | None = None, backend_name: str | None = None) -> WoobSyncResult:
    """Synchronize linked Woob accounts (all configured backends or a specific one)."""
    ensure_backend_from_env()
    woob = create_woob_client()
    load_errors: list[Any] = []
    names_filter = [backend_name] if backend_name else None
    backends = list(woob.load_backends(CapBank, names=names_filter, errors=load_errors).values())

    if not backends:
        if load_errors:
            err_details = "; ".join(f"{e.backend_name}: {e.error}" for e in load_errors)
            return WoobSyncResult(status="error", message=err_details)
        return WoobSyncResult(
            status="error",
            message="Aucun module bancaire Woob configuré. Rendez-vous sur Connexion bancaire.",
        )

    target_db = db_path or DEFAULT_DB_PATH
    try:
        with _woob_sync_lock, db_session(target_db) as conn:
            return _sync_loaded_backends(conn, backends)
    except Exception as exc:
        err_msg = _extract_error_message(exc)
        is_auth = _is_auth_exception(exc)
        status = "expired" if is_auth else "error"
        with db_session(target_db) as conn:
            if backend_name:
                conn.execute(
                    """
                    UPDATE accounts
                    SET sync_status = ?, sync_error = ?
                    WHERE woob_backend_name = ? AND is_archived = 0
                    """,
                    (status, err_msg, backend_name),
                )
            else:
                conn.execute(
                    """
                    UPDATE accounts
                    SET sync_status = ?, sync_error = ?
                    WHERE woob_account_id IS NOT NULL
                      AND (woob_backend_name IS NULL OR woob_backend_name != 'enablebanking')
                      AND is_archived = 0
                    """,
                    (status, err_msg),
                )
        return WoobSyncResult(
            status=status,
            message=err_msg,
            expired_backends=[backend_name] if (is_auth and backend_name) else [],
        )


class RenewalManager:
    """Thread-safe state machine managing asynchronous DSP2 / SécuriPass 2FA renewals."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: str = "idle"
        self._message: str = ""
        self._otp_label: str = ""
        self._error: str = ""
        self._accounts_found: list[dict[str, Any]] = []
        self._sync_result: dict[str, Any] | None = None
        self._updated_at: str = ""
        self._backend_name: str = ""
        self._otp_event = threading.Event()
        self._otp_value: str | None = None

    def _set_state(
        self,
        state: str,
        message: str = "",
        otp_label: str = "",
        error: str = "",
        accounts_found: list[dict[str, Any]] | None = None,
        sync_result: dict[str, Any] | None = None,
        backend_name: str | None = None,
    ) -> None:
        with self._lock:
            self._state = state
            self._message = message
            self._otp_label = otp_label
            self._error = error
            if backend_name is not None:
                self._backend_name = backend_name
            if accounts_found is not None:
                self._accounts_found = accounts_found
            if sync_result is not None:
                self._sync_result = sync_result
            self._updated_at = datetime.now().isoformat(timespec="seconds")

    def get_status(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the current renewal state."""
        with self._lock:
            return {
                "state": self._state,
                "message": self._message,
                "otp_label": self._otp_label,
                "error": self._error,
                "backend_name": self._backend_name,
                "accounts_found": list(self._accounts_found),
                "sync_result": dict(self._sync_result) if self._sync_result else None,
                "updated_at": self._updated_at,
            }

    def submit_otp(self, code: str) -> bool:
        """Deliver a user-entered SMS/OTP code to the waiting Woob renewal thread."""
        with self._lock:
            if self._state != "waiting_otp":
                return False
            self._otp_value = (code or "").strip()
            self._otp_event.set()
            return True

    def start_renewal(
        self,
        db_path: str | None = None,
        run_update: bool = True,
        backend_name: str | None = None,
    ) -> dict[str, Any]:
        """Launch the interactive 2FA renewal + initial sync in a background daemon thread."""
        clean_bname = (backend_name or "").strip()
        with self._lock:
            if self._state in ("updating_modules", "connecting", "waiting_2fa", "waiting_otp", "syncing"):
                return {
                    "state": self._state,
                    "message": self._message,
                    "otp_label": self._otp_label,
                    "error": self._error,
                    "backend_name": self._backend_name,
                }
            self._state = "updating_modules" if run_update else "connecting"
            self._message = (
                "Mise à jour des modules bancaires (Woob)..."
                if run_update
                else "Connexion au serveur bancaire en cours..."
            )
            self._otp_label = ""
            self._error = ""
            self._backend_name = clean_bname
            self._accounts_found = []
            self._sync_result = None
            self._otp_value = None
            self._otp_event.clear()
            self._updated_at = datetime.now().isoformat(timespec="seconds")

        target_db = db_path or DEFAULT_DB_PATH
        thread = threading.Thread(
            target=self._run_renewal_worker,
            args=(target_db, run_update, clean_bname or None),
            daemon=True,
        )
        thread.start()
        return self.get_status()

    def _iter_accounts_interactive(self, backend: Module) -> list[Any]:
        """Execute backend.iter_accounts() handling AppValidation (SécuriPass) and BrowserQuestion (OTP)."""
        if "request_information" in backend.config:
            backend.config["request_information"].set({})

        max_attempts = 6
        for _ in range(max_attempts):
            try:
                return list(backend.iter_accounts())
            except (AppValidation, DecoupledValidation) as exc:
                msg = getattr(exc, "message", "") or (
                    "Veuillez valider la demande SécuriPass sur votre application Ma Banque."
                )
                self._set_state("waiting_2fa", message=msg)
                if "resume" in backend.config:
                    backend.config["resume"].set(True)
                continue
            except BrowserQuestion as exc:
                fields = list(getattr(exc, "fields", []) or [])
                first_field = fields[0] if fields else None
                field_id = getattr(first_field, "id", "code") if first_field else "code"
                field_label = (
                    getattr(first_field, "description", None)
                    or getattr(first_field, "label", None)
                    or "Code de sécurité (SMS / OTP) requis"
                )
                self._otp_event.clear()
                self._set_state(
                    "waiting_otp",
                    message="Saisissez le code de confirmation demandé par votre banque.",
                    otp_label=str(field_label),
                )
                if not self._otp_event.wait(timeout=300):
                    raise TimeoutError("Délai d'attente du code OTP dépassé (5 minutes).")
                with self._lock:
                    code = self._otp_value or ""
                if field_id in backend.config:
                    backend.config[field_id].set(code)
                self._set_state("connecting", message="Vérification du code de confirmation...")
                continue

        raise RuntimeError("Nombre maximal d'étapes d'authentification forte dépassé.")

    def _run_renewal_worker(
        self,
        db_path: str,
        run_update: bool,
        backend_name: str | None = None,
    ) -> None:
        try:
            ensure_backend_from_env()
            woob = create_woob_client()
            if run_update:
                self._set_state("updating_modules", message="Mise à jour des modules bancaires (Woob)...")
                update_woob_modules(woob)

            target_label = backend_name or "vos banques"
            self._set_state("connecting", message=f"Connexion sécurisée à {target_label}...")
            load_errors: list[Any] = []
            names_filter = [backend_name] if backend_name else None
            backends = list(woob.load_backends(CapBank, names=names_filter, errors=load_errors).values())
            if not backends:
                if load_errors:
                    err_details = "; ".join(f"{e.backend_name}: {e.error}" for e in load_errors)
                    raise RuntimeError(err_details)
                raise RuntimeError(
                    "Aucun backend bancaire configuré. Enregistrez vos identifiants sur /bank-connect."
                )

            discovered: list[dict[str, Any]] = []
            renewed_backend_names: set[str] = set()
            renewed_woob_ids: set[str] = set()
            for backend in backends:
                self._set_state("connecting", message=f"Connexion sécurisée ({backend.name})...")
                accs = self._iter_accounts_interactive(backend)
                renewed_backend_names.add(backend.name)
                for acc in accs:
                    serialized = _serialize_woob_account(acc, backend.name)
                    discovered.append(serialized)
                    for key in ("woob_id", "iban", "raw_id"):
                        if serialized.get(key):
                            renewed_woob_ids.add(str(serialized[key]))

            save_discovered_accounts(discovered, replace_backends=renewed_backend_names)

            # Update 90-day consent expiration on linked accounts belonging to the renewed backends
            new_expiry = (date.today() + timedelta(days=90)).isoformat()
            with db_session(db_path) as conn:
                if renewed_backend_names or renewed_woob_ids:
                    b_placeholders = ",".join("?" for _ in renewed_backend_names) if renewed_backend_names else "''"
                    id_placeholders = ",".join("?" for _ in renewed_woob_ids) if renewed_woob_ids else "''"
                    sql = f"""
                        UPDATE accounts
                        SET consent_expires_at = ?, sync_status = 'ok', sync_error = NULL
                        WHERE is_archived = 0
                          AND (
                            woob_backend_name IN ({b_placeholders})
                            OR (woob_backend_name IS NULL AND woob_account_id IN ({id_placeholders}))
                          )
                    """
                    params_upd: list[Any] = [new_expiry, *sorted(renewed_backend_names), *sorted(renewed_woob_ids)]
                    conn.execute(sql, params_upd)

            self._set_state(
                "syncing",
                message="Accès validé ! Synchronisation des opérations en cours...",
                accounts_found=discovered,
            )
            with _woob_sync_lock, db_session(db_path) as conn:
                sync_res = _sync_loaded_backends(conn, backends)

            summary = _format_sync_summary(
                sync_res.imported_count,
                sync_res.reconciled_count,
                sync_res.advanced_recurring_count,
                sync_res.skipped_count,
            )
            self._set_state(
                "success",
                message=f"Accès renouvelé pour 90 jours (jusqu'au {new_expiry}) — {summary}.",
                accounts_found=discovered,
                sync_result={
                    "imported_count": sync_res.imported_count,
                    "reconciled_count": sync_res.reconciled_count,
                    "advanced_recurring_count": sync_res.advanced_recurring_count,
                    "skipped_count": sync_res.skipped_count,
                    "accounts_synced": sync_res.accounts_synced,
                    "consent_expires_at": new_expiry,
                },
            )
        except Exception as exc:
            err_msg = _extract_error_message(exc)
            try:
                with db_session(db_path) as conn:
                    if backend_name:
                        conn.execute(
                            """
                            UPDATE accounts
                            SET sync_status = 'expired', sync_error = ?
                            WHERE woob_backend_name = ? AND is_archived = 0
                            """,
                            (err_msg, backend_name),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE accounts
                            SET sync_status = 'expired', sync_error = ?
                            WHERE woob_account_id IS NOT NULL
                              AND (woob_backend_name IS NULL OR woob_backend_name != 'enablebanking')
                              AND is_archived = 0
                            """,
                            (err_msg,),
                        )
            except Exception:
                pass
            self._set_state(
                "error",
                message="Échec du renouvellement bancaire.",
                error=err_msg,
            )


renewal_manager = RenewalManager()
