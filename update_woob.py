#!/usr/bin/env python3
"""Standalone CLI script for upgrading Woob and updating bank modules in ./woob_data."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime

from services.woob_sync import get_woob_version, run_woob_maintenance_update


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Met à jour le paquet Woob (pip) et les modules bancaires dans ./woob_data."
    )
    parser.add_argument(
        "--skip-pip",
        action="store_true",
        help="Ne met à jour que les modules Woob dans ./woob_data sans exécuter pip install --upgrade.",
    )
    args = parser.parse_args(argv)

    _log(f"Démarrage de la maintenance Woob (version actuelle : {get_woob_version()})...")
    result = run_woob_maintenance_update(run_pip_upgrade=not args.skip_pip)

    for line in str(result.get("log") or "").splitlines():
        if line.strip():
            _log(line)

    if result.get("ok"):
        _log(
            f"SUCCÈS — Woob {result.get('version_before')} -> {result.get('version_after')}."
        )
        return 0

    _log(f"ERREUR — Statut : {result.get('status')}.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
