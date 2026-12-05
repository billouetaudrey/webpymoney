# WebPyMoney

Application web de gestion de finances personnelles inspirée de **Microsoft Money**, écrite en Python (Flask, SQLite3, Pandas, Plotly, Woob, Bootstrap 5).

## Fonctionnalités

- **Synchronisation bancaire automatique (Woob / Crédit Agricole)** :
  - Module `cragr` configurable via `.env` (`CA_WEBSITE`, `CA_LOGIN`, `CA_PASSWORD`) ou depuis l'interface `/bank-connect` (`./woob_data/backends` en permissions `0600`).
  - Isolation complète de la configuration, des modules et des cookies de session dans `./woob_data` (`WOOB_WORKDIR`).
  - Bouton intégré **« Renew Account »** gérant l'authentification forte **DSP2 / SécuriPass** (`AppValidation`) et les codes **OTP/SMS** (`BrowserQuestion`) de manière asynchrone avec suivi en temps réel et renouvellement du consentement pour 90 jours.
  - Transition propre depuis les imports OFX (fenêtre de chevauchement de 3 jours sans doublons), prise en charge des opérations *à venir* (`pending_`), et script CLI autonome `sync_bank.py` pour automatisation via `cron` / `systemd` (code retour `0` OK, `2` SécuriPass requis, `1` erreur).
- **Rapprochement automatique & fusion d'opérations** :
  - Lors des synchronisations Woob et imports OFX, détection automatique des opérations en attente (`is_reconciled = 0`, `fitid` vide ou `pending_*`, montant identique à ± 7 jours) pour fusionner sur place sans doublon en conservant le tiers et la catégorie utilisateur.
  - Rapprochement automatique avec l'échéancier des mensualités actives (montant identique à ± 7 jours) avec avancement automatique à l'échéance suivante.
  - Sélection multiple et bouton **« Fusionner les 2 opérations »** dans `/transactions` (`POST /transactions/merge`) pour combiner manuellement d'éventuels doublons et recalculer le solde instantanément.
- **Multi-comptes bancaires** : comptes courants, épargne, cartes/crédit, espèces, placements ; création, renommage complet (avec mise à jour des libellés de virements internes), solde de départ, archivage et suppression.
- **Import bancaire OFX / QFX** : pré-traitement d'encodage pour les banques françaises (`ISO-8859-1`, `ISO-8859-15`, `Windows-1252`, `UTF-8`), dédoublonnage par `FITID`, auto-catégorisation par mots-clés et **rapprochement intelligent** avec les mensualités existantes ou à venir.
- **Import Microsoft Money (`.qif`)** : prise en charge des exports QIF français (`Windows-1252`, dates `JJ/MM'AAAA`, virgules décimales, `Solde initial`, opérations ventilées, pointage `CX`/`C*`, virements `[Compte]`, création de comptes et catégories).
- **Mensualités & Échéancier** : revenus et dépenses récurrents (`hebdomadaire`, `bimensuel`, `mensuel`, `trimestriel`, `annuel`, `tous les 2 ans`), matérialisation automatique, export/import CSV en masse et fichier modèle ([exemple_mensualites.csv](exemple_mensualites.csv)).
- **Évolution & Projections long terme** : page dédiée **Évolution** (`/evolution`) avec sélection rapide (`Aujourd'hui`, `Mois`, `3 prochains mois`, `Année`, `Personnalisé`), sélection de plage `Du / Au`, synchronisation avec le zoom souris Plotly et détail mois par mois jusqu'à plusieurs années.
- **Catégories & Budgets** : budgets mensuels, suivi de consommation, règles de mots-clés OFX.
- **Interface responsive** : Bootstrap 5.3 + Bootstrap Icons + Plotly.js via CDN, thème clair/sombre persistant.

## Lancement rapide avec Docker

```bash
docker compose up -d --build
```

L'application est ensuite accessible sur `http://localhost:6100` (base SQLite dans `./data/pymoney.db` et sessions Woob dans `./woob_data`).

## Lancement local (Python 3.12+)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

## Synchronisation planifiée (CLI)

```bash
.venv/bin/python sync_bank.py
```

Codes de retour de `sync_bank.py` :
- `0` : synchronisation réussie
- `2` : authentification DSP2 / SécuriPass expirée (cliquer sur **Renew Account** dans l'interface web)
- `1` : erreur technique ou module non configuré

## Variables d'environnement optionnelles

- `HOST` (défaut : `127.0.0.1`)
- `PORT` (défaut : `6100`)
- `WEBPYMONEY_DB_PATH` / `PYMONEY_DB_PATH` (chemin vers la base SQLite)
- `WOOB_WORKDIR` (répertoire de travail Woob, défaut : `./woob_data`)
- `CA_WEBSITE`, `CA_LOGIN`, `CA_PASSWORD` (optionnels via `.env` pour préconfigurer `cragr`)
- `WEBPYMONEY_SECRET_KEY` (clé secrète Flask)
