# WebPyMoney

Application web de gestion de finances personnelles inspirée de **Microsoft Money**, écrite en Python (Flask, SQLite3, Pandas, Plotly, Bootstrap 5).

## Fonctionnalités

- **Multi-comptes bancaires** : comptes courants, épargne, cartes/crédit, espèces, placements ; création, renommage complet (avec mise à jour des libellés de virements internes), solde de départ, archivage et suppression.
- **Import bancaire OFX / QFX** : pré-traitement d'encodage pour les banques françaises (`ISO-8859-1`, `ISO-8859-15`, `Windows-1252`, `UTF-8`), dédoublonnage par `FITID`, auto-catégorisation par mots-clés et **rapprochement intelligent** avec les mensualités existantes ou à venir.
- **Import Microsoft Money (`.qif`)** : prise en charge des exports QIF français (`Windows-1252`, dates `JJ/MM'AAAA`, virgules décimales, `Solde initial`, opérations ventilées, pointage `CX`/`C*`, virements `[Compte]`, création de comptes et catégories).
- **Mensualités & Échéancier** : revenus et dépenses récurrents (`hebdomadaire`, `bimensuel`, `mensuel`, `trimestriel`, `annuel`, `tous les 2 ans`), matérialisation automatique, export/import CSV en masse et fichier modèle ([exemple_mensualites.csv](exemple_mensualites.csv)).
- **Évolution & Projections long terme** : page dédiée **Évolution** avec sélection rapide (`Aujourd'hui`, `Mois`, `3 prochains mois`, `Année`, `Personnalisé`), sélection de plage `Du / Au`, synchronisation avec le zoom souris Plotly et détail mois par mois jusqu'à plusieurs années.
- **Catégories & Budgets** : budgets mensuels, suivi de consommation, règles de mots-clés OFX.
- **Interface responsive** : Bootstrap 5.3 + Bootstrap Icons + Plotly.js via CDN, thème clair/sombre persistant.

## Lancement rapide avec Docker

```bash
docker compose up -d --build
```

L'application est ensuite accessible sur `http://localhost:6100` (données SQLite persistées dans `./data/pymoney.db`).

## Lancement local (Python 3.12+)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

Variables d'environnement optionnelles :
- `HOST` (défaut : `127.0.0.1`)
- `PORT` (défaut : `6100`)
- `WEBPYMONEY_DB_PATH` / `PYMONEY_DB_PATH` (chemin vers la base SQLite)
- `WEBPYMONEY_SECRET_KEY` (clé secrète Flask)
