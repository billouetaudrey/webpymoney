"""Enable Banking (PSD2/DSP2 OpenBanking) connector for personal Revolut synchronization."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

import jwt
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from database import DEFAULT_DB_PATH, db_session, detect_cross_account_transfers
from services.reconciliation import process_imported_bank_transaction

ENABLE_BANKING_API_BASE = "https://api.enablebanking.com"
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_eb_sync_lock = threading.Lock()
_UUID_LIKE_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


@dataclass
class EnableBankingSyncResult:
    """Result summary for an Enable Banking (Revolut) synchronization run."""

    status: str = "ok"  # 'ok' | 'expired' | 'error' | 'not_configured'
    imported_count: int = 0
    reconciled_count: int = 0
    advanced_recurring_count: int = 0
    skipped_count: int = 0
    accounts_synced: int = 0
    discovered_accounts: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""
    min_consent_days_left: int | None = None
    added_count: int = 0
    added_transactions: list[dict[str, Any]] = field(default_factory=list)
    synced_at: str = ""
    alerts: list[str] = field(default_factory=list)


def _get_workdir() -> str:
    workdir = os.environ.get("WOOB_WORKDIR") or os.path.join(_PROJECT_ROOT, "woob_data")
    os.makedirs(workdir, exist_ok=True)
    return workdir


def _config_path() -> str:
    return os.path.join(_get_workdir(), "enablebanking.json")


def _default_key_path() -> str:
    return os.path.join(_get_workdir(), "enablebanking_key.pem")


def _default_cert_path() -> str:
    return os.path.join(_get_workdir(), "enablebanking_cert.pem")


def load_config() -> dict[str, Any]:
    """Load persisted Enable Banking configuration and session state from ./woob_data."""
    path = _config_path()
    data: dict[str, Any] = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}

    env_app = (os.environ.get("EB_APP_ID") or "").strip()
    env_key = (os.environ.get("EB_PRIVATE_KEY_PATH") or "").strip()
    if env_app and not data.get("app_id"):
        data["app_id"] = env_app
    if env_key and not data.get("private_key_path"):
        data["private_key_path"] = env_key
    return data


def save_config(cfg: dict[str, Any]) -> None:
    """Save Enable Banking configuration safely with 0600 permissions."""
    path = _config_path()
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def generate_rsa_keypair() -> str:
    """Generate a local RSA-2048 private key + self-signed certificate PEM for Enable Banking."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "WebPyMoney Enable Banking"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "WebPyMoney Self-Hosted"),
        ]
    )
    now_utc = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now_utc - timedelta(days=1))
        .not_valid_after(now_utc + timedelta(days=3650))
        .sign(private_key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    priv_path = _default_key_path()
    cert_path = _default_cert_path()
    with open(priv_path, "wb") as fh:
        fh.write(priv_pem)
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass

    with open(cert_path, "wb") as fh:
        fh.write(cert_pem)

    cfg = load_config()
    cfg["private_key_path"] = priv_path
    save_config(cfg)
    return cert_pem.decode("utf-8")


def get_public_certificate_pem() -> str:
    """Return existing self-signed certificate or derive public key PEM from configured private key."""
    cert_path = _default_cert_path()
    if os.path.exists(cert_path):
        try:
            with open(cert_path, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            pass

    cfg = load_config()
    key_path = cfg.get("private_key_path") or _default_key_path()
    if os.path.exists(key_path):
        try:
            with open(key_path, "rb") as fh:
                priv = serialization.load_pem_private_key(fh.read(), password=None)
            return (
                priv.public_key()
                .public_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo,
                )
                .decode("utf-8")
                .strip()
            )
        except Exception:
            pass
    return ""


def save_credentials(
    *,
    app_id: str,
    private_key_pem: str = "",
    aspsp_country: str = "FR",
    aspsp_name: str = "Revolut",
    redirect_url: str = "",
) -> None:
    """Persist Enable Banking App ID, private key PEM (if provided), and Revolut preferences."""
    clean_app = (app_id or "").strip()
    if not clean_app:
        raise ValueError("L'Application ID Enable Banking est requis.")

    cfg = load_config()
    key_path = cfg.get("private_key_path") or _default_key_path()

    clean_pem = (private_key_pem or "").strip()
    if clean_pem:
        # Validate PEM parses cleanly before writing
        try:
            serialization.load_pem_private_key(clean_pem.encode("utf-8"), password=None)
        except Exception as exc:
            raise ValueError(f"Clé privée RSA PEM invalide : {exc}") from exc
        key_path = _default_key_path()
        with open(key_path, "w", encoding="utf-8") as fh:
            fh.write(clean_pem + "\n")
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
    elif not os.path.exists(key_path):
        raise ValueError("Aucune clé privée PEM trouvée : collez votre clé privée ou générez-en une ci-dessous.")

    cfg["app_id"] = clean_app
    cfg["private_key_path"] = key_path
    cfg["aspsp_country"] = (aspsp_country or "FR").strip().upper()
    cfg["aspsp_name"] = (aspsp_name or "Revolut").strip()
    if redirect_url:
        cfg["redirect_url"] = redirect_url.strip()
    save_config(cfg)


def clear_session_and_config() -> None:
    """Remove persisted Enable Banking session and configuration."""
    for path in (_config_path(), _default_key_path(), _default_cert_path()):
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def is_configured() -> bool:
    """Return True when Enable Banking App ID and private key exist."""
    cfg = load_config()
    key_path = cfg.get("private_key_path") or _default_key_path()
    return bool(cfg.get("app_id") and os.path.exists(key_path))


def get_status() -> dict[str, Any]:
    """Return non-sensitive Enable Banking status metadata for the UI."""
    cfg = load_config()
    key_path = cfg.get("private_key_path") or _default_key_path()
    has_key = os.path.exists(key_path)
    has_session = bool(cfg.get("session_id"))
    exp_str = str(cfg.get("consent_expires_at") or "")[:10]
    days_left: int | None = None
    if exp_str:
        try:
            days_left = (date.fromisoformat(exp_str) - date.today()).days
        except ValueError:
            days_left = None

    return {
        "configured": bool(cfg.get("app_id") and has_key),
        "has_key": has_key,
        "has_session": has_session,
        "app_id": cfg.get("app_id", ""),
        "aspsp_country": cfg.get("aspsp_country", "FR"),
        "aspsp_name": cfg.get("aspsp_name", "Revolut"),
        "redirect_url": cfg.get("redirect_url", ""),
        "session_id": cfg.get("session_id", ""),
        "consent_expires_at": exp_str,
        "days_left": days_left,
        "public_cert_pem": get_public_certificate_pem(),
        "discovered_accounts": list(cfg.get("accounts") or []),
    }


def _build_jwt(cfg: dict[str, Any] | None = None) -> str:
    """Create a short-lived RS256 Bearer JWT signed with the Enable Banking private key."""
    conf = cfg or load_config()
    app_id = (conf.get("app_id") or "").strip()
    key_path = conf.get("private_key_path") or _default_key_path()
    if not app_id or not os.path.exists(key_path):
        raise RuntimeError("Enable Banking non configuré (App ID ou clé privée PEM manquant).")

    with open(key_path, "r", encoding="utf-8") as fh:
        private_key_pem = fh.read()

    now_ts = int(time.time())
    payload = {
        "iss": "enablebanking.com",
        "aud": "api.enablebanking.com",
        "iat": now_ts,
        "exp": now_ts + 3600,
    }
    return jwt.encode(
        payload,
        private_key_pem,
        algorithm="RS256",
        headers={"typ": "JWT", "alg": "RS256", "kid": app_id},
    )


def _api_request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Perform an authenticated HTTP request against api.enablebanking.com."""
    token = _build_jwt(cfg)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    url = f"{ENABLE_BANKING_API_BASE}{path}"
    resp = requests.request(
        method,
        url,
        headers=headers,
        params=params,
        json=json_body,
        timeout=30,
    )
    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        data = {"message": resp.text}
    return resp.status_code, data


def resolve_revolut_aspsp(country: str = "FR", preferred_name: str = "Revolut") -> tuple[str, str, int]:
    """Query Enable Banking /aspsps to resolve exact Revolut connector name and max consent days."""
    status, data = _api_request("GET", "/aspsps", params={"country": country})
    if status != 200:
        msg = data.get("message") or data.get("detail") or f"HTTP {status}"
        raise RuntimeError(f"Erreur Enable Banking /aspsps : {msg}")

    aspsps = data.get("aspsps") or []
    revolut_matches = [
        item for item in aspsps
        if "revolut" in str(item.get("name") or "").lower()
    ]
    if not revolut_matches:
        # Fallback cleanly to user preference if country list is filtered
        return preferred_name or "Revolut", country, 90

    chosen = next(
        (m for m in revolut_matches if str(m.get("name") or "").lower() == (preferred_name or "revolut").lower()),
        revolut_matches[0],
    )
    max_sec = chosen.get("maximum_consent_validity")
    try:
        max_days = max(1, min(180, int(int(max_sec) / 86400))) if max_sec else 90
    except (TypeError, ValueError):
        max_days = 90
    return str(chosen.get("name") or "Revolut"), str(chosen.get("country") or country), max_days


def start_revolut_auth(redirect_url: str) -> str:
    """Initiate PSD2 OAuth consent session at Enable Banking for Revolut and return authorization URL."""
    cfg = load_config()
    country = (cfg.get("aspsp_country") or "FR").upper()
    wanted_name = cfg.get("aspsp_name") or "Revolut"
    resolved_name, resolved_country, max_days = resolve_revolut_aspsp(country, wanted_name)

    valid_until = (datetime.now(timezone.utc) + timedelta(days=min(90, max_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = secrets.token_urlsafe(24)

    body = {
        "access": {
            "balances": True,
            "transactions": True,
            "valid_until": valid_until,
        },
        "aspsp": {
            "name": resolved_name,
            "country": resolved_country,
        },
        "state": state,
        "redirect_url": redirect_url.strip(),
        "psu_type": "personal",
    }
    status, data = _api_request("POST", "/auth", json_body=body, cfg=cfg)
    if status not in (200, 201) or not data.get("url"):
        msg = data.get("message") or data.get("detail") or json.dumps(data)
        raise RuntimeError(f"Échec initiation auth Enable Banking : {msg}")

    cfg["pending_state"] = state
    cfg["pending_valid_until"] = valid_until[:10]
    cfg["redirect_url"] = redirect_url.strip()
    cfg["aspsp_name"] = resolved_name
    cfg["aspsp_country"] = resolved_country
    save_config(cfg)
    return str(data["url"])


def _extract_code_and_state(code_or_url: str, explicit_state: str | None = None) -> tuple[str, str | None]:
    raw = (code_or_url or "").strip()
    if raw.startswith("http://") or raw.startswith("https://") or "code=" in raw:
        parsed = urlparse(raw if "://" in raw else f"https://dummy/?{raw.lstrip('?')}")
        qs = parse_qs(parsed.query)
        err = (qs.get("error_description") or qs.get("error") or [""])[0]
        if err:
            raise RuntimeError(f"Autorisation refusée : {err}")
        code = (qs.get("code") or [""])[0].strip()
        state = (qs.get("state") or [explicit_state or ""])[0].strip() or explicit_state
        return code, state
    return raw, explicit_state


def _fetch_account_balance(uid: str, cfg: dict[str, Any]) -> tuple[float, str]:
    status, data = _api_request("GET", f"/accounts/{uid}/balances", cfg=cfg)
    if status != 200:
        return 0.0, "EUR"
    balances = data.get("balances") or []
    preferred_types = ("CLBD", "XPCD", "ITBD", "VALU")
    chosen = None
    for ptype in preferred_types:
        chosen = next((b for b in balances if b.get("balance_type") == ptype), None)
        if chosen:
            break
    if not chosen and balances:
        chosen = balances[0]
    if not chosen:
        return 0.0, "EUR"

    amt_obj = chosen.get("balance_amount") or {}
    try:
        val = round(float(amt_obj.get("amount", 0.0)), 2)
    except (TypeError, ValueError):
        val = 0.0
    curr = str(amt_obj.get("currency") or "EUR").upper()
    return val, curr


def complete_revolut_auth(
    code_or_url: str,
    state: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Exchange Enable Banking OAuth code for a session, discover Revolut accounts, and sync."""
    code, parsed_state = _extract_code_and_state(code_or_url, state)
    if not code:
        raise ValueError("Code d'autorisation OAuth manquant.")

    cfg = load_config()
    expected_state = cfg.get("pending_state")
    if expected_state and parsed_state and parsed_state != expected_state:
        raise RuntimeError("Paramètre de sécurité OAuth 'state' invalide.")

    status, data = _api_request("POST", "/sessions", json_body={"code": code}, cfg=cfg)
    if status not in (200, 201) or not data.get("session_id"):
        msg = data.get("message") or data.get("detail") or json.dumps(data)
        raise RuntimeError(f"Erreur création session Enable Banking : {msg}")

    session_id = str(data["session_id"])
    valid_until = str((data.get("access") or {}).get("valid_until") or cfg.get("pending_valid_until") or "")[:10]
    if not valid_until:
        valid_until = (date.today() + timedelta(days=90)).isoformat()

    raw_accounts = data.get("accounts") or []
    discovered: list[dict[str, Any]] = []
    for acc in raw_accounts:
        uid = str(acc.get("uid") or "").strip()
        if not uid:
            continue
        iban = str((acc.get("account_id") or {}).get("iban") or acc.get("iban") or "").strip()
        currency = str(acc.get("currency") or "EUR").upper()
        name = str(acc.get("name") or acc.get("details") or f"Revolut {currency}").strip()
        bal_val, bal_curr = _fetch_account_balance(uid, cfg)
        discovered.append(
            {
                "woob_id": f"eb:{uid}",
                "uid": uid,
                "iban": iban,
                "label": name,
                "number": iban or uid,
                "balance": bal_val,
                "currency": currency or bal_curr,
                "backend_name": "enablebanking",
            }
        )

    cfg["session_id"] = session_id
    cfg["consent_expires_at"] = valid_until
    cfg["accounts"] = discovered
    cfg.pop("pending_state", None)
    cfg.pop("pending_valid_until", None)
    save_config(cfg)

    if db_path:
        with db_session(db_path) as conn:
            conn.execute(
                """
                UPDATE accounts
                SET consent_expires_at = ?, sync_status = 'ok', sync_error = NULL
                WHERE woob_backend_name = 'enablebanking' AND is_archived = 0
                """,
                (valid_until,),
            )

    return {
        "session_id": session_id,
        "consent_expires_at": valid_until,
        "accounts": discovered,
    }


def _parse_eb_amount(tx: dict[str, Any]) -> float | None:
    amt_obj = tx.get("transaction_amount") or {}
    try:
        raw_val = float(amt_obj.get("amount"))
    except (TypeError, ValueError):
        return None
    indicator = str(tx.get("credit_debit_indicator") or "").upper()
    if indicator == "DBIT":
        return -abs(round(raw_val, 2))
    if indicator == "CRDT":
        return abs(round(raw_val, 2))
    return round(raw_val, 2)


def _normalize_eb_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _extract_eb_labels(tx: dict[str, Any], amount: float) -> tuple[str, str]:
    creditor = str((tx.get("creditor") or {}).get("name") or "").strip()
    debtor = str((tx.get("debtor") or {}).get("name") or "").strip()
    remittance = " ".join(str(x).strip() for x in (tx.get("remittance_information") or []) if str(x).strip())
    remittance = _normalize_eb_text(remittance)

    if amount < 0:
        payee = creditor or remittance or "Opération Revolut"
    else:
        payee = debtor or remittance or "Virement Revolut"
    memo = "" if remittance == payee else remittance
    return _normalize_eb_text(payee), memo


def _build_eb_fitid(uid: str, tx: dict[str, Any], tx_date: str, amount: float, label: str, occurrence: int) -> str:
    ref = str(tx.get("entry_reference") or tx.get("transaction_id") or "").strip()
    if ref and not _UUID_LIKE_RE.match(ref):
        base = f"eb_{ref}"
        return base if occurrence <= 1 else f"{base}#{occurrence}"
    raw_payload = f"{uid}|{tx_date}|{amount:.2f}|{_normalize_eb_text(label)}"
    payload = raw_payload if occurrence <= 1 else f"{raw_payload}#{occurrence}"
    return "eb_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _sync_single_eb_account(
    conn: sqlite3.Connection,
    local_acc: sqlite3.Row,
    uid: str,
    cfg: dict[str, Any],
    now_iso: str,
) -> tuple[int, int, int, int]:
    """Fetch and reconcile transactions for one linked Enable Banking Revolut account."""
    local_id = int(local_acc["id"])
    last_synced = str(local_acc["last_synced_at"] or "")[:10]
    if last_synced:
        try:
            date_from = (date.fromisoformat(last_synced) - timedelta(days=5)).isoformat()
        except ValueError:
            date_from = (date.today() - timedelta(days=90)).isoformat()
    else:
        date_from = (date.today() - timedelta(days=90)).isoformat()

    all_txs: list[dict[str, Any]] = []
    continuation_key: str | None = None
    for _ in range(20):
        params: dict[str, Any] = {"date_from": date_from}
        if continuation_key:
            params["continuation_key"] = continuation_key
        status, data = _api_request("GET", f"/accounts/{uid}/transactions", params=params, cfg=cfg)
        if status in (401, 403):
            msg = data.get("message") or "Consentement Revolut (DSP2) expiré."
            raise PermissionError(msg)
        if status != 200:
            msg = data.get("message") or data.get("detail") or f"HTTP {status}"
            raise RuntimeError(f"Erreur API Enable Banking ({status}) : {msg}")

        all_txs.extend(data.get("transactions") or [])
        continuation_key = data.get("continuation_key")
        if not continuation_key:
            break

    # If brand new linked account with 0 transactions & 0 initial_balance, align initial_balance from bank balance
    bank_bal, _ = _fetch_account_balance(uid, cfg)

    imported = 0
    reconciled = 0
    advanced_recurring = 0
    skipped = 0
    added_transactions: list[dict[str, Any]] = []
    seen_fp_counts: dict[tuple[bool, str, float, str], int] = {}

    for tx in all_txs:
        tx_status = str(tx.get("status") or "BOOK").upper()
        if tx_status in ("CANC", "RJCT"):
            continue
        is_coming = tx_status == "PDNG"

        tx_date_str = str(
            tx.get("booking_date") or tx.get("transaction_date") or tx.get("value_date") or ""
        ).strip()[:10]
        if not tx_date_str:
            tx_date_str = date.today().isoformat()

        amount = _parse_eb_amount(tx)
        if amount is None:
            continue

        payee, memo = _extract_eb_labels(tx, amount)
        fp_key = (is_coming, tx_date_str, amount, f"{payee}|{memo}")
        occ = seen_fp_counts.get(fp_key, 0) + 1
        seen_fp_counts[fp_key] = occ
        fitid = _build_eb_fitid(uid, tx, tx_date_str, amount, f"{payee}|{memo}", occ)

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

    # Align opening initial_balance on brand new account if initial_balance == 0 and no prior pre-sync balance
    if abs(float(local_acc["initial_balance"] or 0.0)) < 0.01 and int(local_acc["transaction_count"] if "transaction_count" in local_acc.keys() else 0) == 0:
        row_sum = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN is_reconciled = 1 AND date <= ? THEN amount ELSE 0 END), 0.0) FROM transactions WHERE account_id = ?",
            (date.today().isoformat(), local_id),
        ).fetchone()
        net_settled = float(row_sum[0] or 0.0)
        computed_initial = round(bank_bal - net_settled, 2)
        if abs(computed_initial) >= 0.01:
            conn.execute("UPDATE accounts SET initial_balance = ? WHERE id = ?", (computed_initial, local_id))

    conn.execute(
        """
        UPDATE accounts
        SET last_synced_at = ?, sync_status = 'ok', sync_error = NULL
        WHERE id = ?
        """,
        (now_iso, local_id),
    )
    return imported, reconciled, advanced_recurring, skipped, added_transactions


def sync_enablebanking_accounts(db_path: str | None = None) -> EnableBankingSyncResult:
    """Synchronize all linked Enable Banking (Revolut) accounts into SQLite."""
    cfg = load_config()
    if not is_configured() or not cfg.get("session_id"):
        return EnableBankingSyncResult(
            status="not_configured",
            message="Enable Banking (Revolut) n'est pas encore connecté.",
        )

    target_db = db_path or DEFAULT_DB_PATH
    with _eb_sync_lock, db_session(target_db) as conn:
        linked_rows = conn.execute(
            """
            SELECT a.*,
                   (SELECT COUNT(*) FROM transactions t WHERE t.account_id = a.id) AS transaction_count
            FROM accounts a
            WHERE a.is_archived = 0
              AND (a.woob_backend_name = 'enablebanking' OR a.woob_account_id LIKE 'eb:%')
            ORDER BY a.id ASC
            """
        ).fetchall()

        if not linked_rows:
            return EnableBankingSyncResult(
                status="ok",
                message="Aucun compte Revolut lié à Enable Banking.",
            )

        imported = 0
        reconciled = 0
        advanced_recurring = 0
        skipped = 0
        synced = 0
        added_transactions_total: list[dict[str, Any]] = []
        now_iso = datetime.now().isoformat(timespec="seconds")

        try:
            for row in linked_rows:
                raw_id = str(row["woob_account_id"] or "")
                uid = raw_id[3:] if raw_id.startswith("eb:") else raw_id
                if not uid:
                    continue
                imp, rec, adv, skp, added_txs = _sync_single_eb_account(conn, row, uid, cfg, now_iso)
                imported += imp
                reconciled += rec
                advanced_recurring += adv
                skipped += skp
                synced += 1
                added_transactions_total.extend(added_txs)

            if synced > 0:
                detect_cross_account_transfers(conn)
        except PermissionError as exc:
            conn.execute(
                """
                UPDATE accounts
                SET sync_status = 'expired', sync_error = ?
                WHERE is_archived = 0 AND (woob_backend_name = 'enablebanking' OR woob_account_id LIKE 'eb:%')
                """,
                (str(exc),),
            )
            return EnableBankingSyncResult(status="expired", message=str(exc))
        except Exception as exc:
            conn.execute(
                """
                UPDATE accounts
                SET sync_status = 'error', sync_error = ?
                WHERE is_archived = 0 AND (woob_backend_name = 'enablebanking' OR woob_account_id LIKE 'eb:%')
                """,
                (str(exc),),
            )
            return EnableBankingSyncResult(status="error", message=str(exc))

        min_days: int | None = None
        exp_str = str(cfg.get("consent_expires_at") or "")[:10]
        if exp_str:
            try:
                min_days = (date.fromisoformat(exp_str) - date.today()).days
            except ValueError:
                pass

        alerts: list[str] = []
        if min_days is not None and min_days < 7:
            alerts.append(f"Revolut DSP2 expire dans {min_days} jour(s)")

        return EnableBankingSyncResult(
            status="ok",
            imported_count=imported,
            reconciled_count=reconciled,
            advanced_recurring_count=advanced_recurring,
            skipped_count=skipped,
            accounts_synced=synced,
            discovered_accounts=list(cfg.get("accounts") or []),
            message=(
                f"Synchronisation Revolut (Enable Banking) : {imported} nouvelle(s) opération(s), "
                f"{reconciled} rapprochée(s), {skipped} ignorée(s)."
            ),
            min_consent_days_left=min_days,
            added_count=imported,
            added_transactions=added_transactions_total,
            synced_at=now_iso,
            alerts=alerts,
        )
