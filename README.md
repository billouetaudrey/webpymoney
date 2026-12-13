# WebPyMoney

Application web de gestion de finances personnelles inspirée de **Microsoft Money**, écrite en Python (Flask, SQLite3, Pandas, Plotly, Woob, Bootstrap 5).

## Fonctionnalités

- **Synchronisation bancaire automatique Multibanques (Woob + Revolut OpenBanking DSP2)** :
  - Catalogue complet des banques françaises (`cragr` Crédit Agricole avec sélecteur de caisse régionale, `boursorama`, `bp`, `caissedepargne`, `creditmutuel`, `cic`, `bnporibas`, `societegenerale`, `fortuneo`, `lcl`, `hellobank`, **Revolut (OpenBanking DSP2)** + module personnalisé), avec sections distinctes (`[cragr_1]`, `[boursorama_1]`, etc.) dans `./woob_data/backends` (`0600`).
  - **Synchronisation Revolut (OpenBanking DSP2 via Enable Banking)** : sélectionnable directement depuis la liste des banques sur `/bank-connect` (affichage contextuel de la configuration RSA/OAuth DSP2 90 j, pagination `continuation_key`, gestion `BOOK`/`PDNG` et déclenchement conjoint depuis **« Synchroniser »** et `sync_bank.py`).
  - Isolation complète de la configuration, des modules et des cookies de session dans `./woob_data` (`WOOB_WORKDIR`).
  - Bouton intégré **« Renew Account »** par banque gérant l'authentification forte **DSP2 / SécuriPass** (`AppValidation`) et les codes **OTP/SMS** (`BrowserQuestion`) de manière asynchrone avec renouvellement pour 90 jours.
  - Maintenance intégrée depuis `/bank-connect` (**« Mettre à jour Woob »**, `POST /bank/woob-update`) et script CLI `update_woob.py` (`--skip-pip` supporté).
  - **Notifications Telegram paramétrables** (`services/telegram_notifier.py`, carte dédiée sur `/bank-connect`) : déclenchées après `sync_bank.py` (cron) et `POST /bank/sync`, configurables à chaud via `app_settings` (avec repli sur `TELEGRAM_BOT_TOKEN` et `TELEGRAM_CHAT_ID` dans `.env` / `.env.example`), sélection des comptes, soldes, date/heure, détail des nouvelles opérations, alerte DSP2 et bouton de test immédiat.
  - Transition propre depuis les imports OFX (fenêtre de chevauchement de 3 jours sans doublons), empreintes `FITID` déterministes (immunisées contre les UUID aléatoires après renouvellement 2FA/SécuriPass), prise en charge des opérations *à venir* (`pending_`), et script CLI autonome `sync_bank.py` pour automatisation via `cron` / `systemd` (code retour `0` OK, `2` SécuriPass requis, `1` erreur).
- **Tableau de bord personnalisable, pliable & capacité d'épargne** :
  - Vue distincte et pliable par compte avec sauvegarde d'état (`localStorage`), bouton **Tout plier / Tout déplier**, **Solde actuel**, **Solde pointé** et **Solde minimum du mois en cours** calculé jour par jour (réel + mensualités).
  - **Capacité d'épargne** activable par compte (épargne mensuelle structurelle, épargne réelle du mois hors virements, marge avant solde minimum, projection à 12 mois).
  - Modale **« Personnaliser »** sauvegardée côté serveur dans `app_settings` (bandeau global, graphiques/blocs par compte, visibilité des comptes).
  - Audit strict des totaux Revenus / Dépenses *(hors virements internes et soldes initiaux dupliqués)*, avec détection automatique des virements inter-comptes (`± 3 jours`, montants opposés) et libellés d'épargne/transfert lors des imports Woob, OFX, QIF et mensualités.
- **Modes de paiement intelligents & contextuels (`payment_method`)** :
  - Badges colorés sur `/transactions` et `/recurring`, héritage automatique des mensualités vers les opérations générées et filtre dédié.
  - Liste adaptée dynamiquement selon le sens de l'opération : **Versement**, **Virement**, **Dépôt d'espèces** ou **Dépôt de chèque** pour un **Revenu (+)** ; **Carte bancaire**, **Chèque**, **Prélèvement**, **Virement** ou **Espèces** pour une **Dépense (-)**.
  - Détection automatique par mots-clés (Python + trigger SQLite `trg_transactions_infer_payment_method`) lors des synchronisations et imports.
- **Rapprochement automatique & fusion d'opérations** :
  - Lors des synchronisations Woob et imports OFX, détection automatique des opérations en attente (`is_reconciled = 0`, `fitid` vide ou `pending_*`, montant identique à ± 7 jours) pour fusionner sur place sans doublon en conservant le tiers et la catégorie utilisateur.
  - Rapprochement automatique avec l'échéancier des mensualités actives (montant identique à ± 7 jours) avec avancement automatique à l'échéance suivante.
  - **Protection anti-réimport (`ignored_fitids`)** : mémorisation automatique via triggers SQLite du `FITID` de toute opération supprimée ou écartée lors d'une fusion afin d'empêcher sa réimportation par Woob, OFX ou CSV.
  - Sélection multiple et bouton **« Fusionner les 2 opérations »** dans `/transactions` (`POST /transactions/merge`) pour combiner manuellement d'éventuels doublons et recalculer le solde instantanément.
  - **Rapprochement bancaire (`R`) dans `/transactions`** : badge vert `R` (annulable via `POST /transactions/<id>/unreconcile`) ou bouton **« Rapprocher »** ouvrant une modale à 3 modes (`GET /api/transactions/<id>/reconcile-options` & `POST /transactions/<id>/reconcile`) : associer une mensualité existante avec avancement automatique de son échéance, créer une nouvelle mensualité pré-remplie, ou marquer `R` simplement, avec filtrage instantané sans bouton de validation (menus déroulants, mois et recherche texte avec debounce `400 ms`), filtre dédié **Rapprochées (`R`) / À rapprocher** (`?reconciled=1` / `?reconciled=0`) et affichage du **Solde rapproché (`R`)** sur le Tableau de bord et le filtre par compte.
- **Multi-comptes bancaires** : comptes courants, épargne, cartes/crédit, espèces, placements ; création, renommage complet (avec mise à jour des libellés de virements internes), solde de départ, archivage et suppression.
- **Import bancaire OFX / QFX** : pré-traitement d'encodage pour les banques françaises (`ISO-8859-1`, `ISO-8859-15`, `Windows-1252`, `UTF-8`), dédoublonnage par `FITID`, auto-catégorisation par mots-clés et **rapprochement intelligent** avec les mensualités existantes ou à venir.
- **Import Revolut (`.csv`)** : prise en charge des relevés CSV Revolut **compte courant** et **épargne / Compte boosté** français (`Date, Description, Taux d'intérêt brut, Argent entrant, Argent sortant, Solde`, mois français `avr.`, `févr.`, `juil.`, `déc.`), anglais et hérités (`POST /transactions/import-revolut`, séparateur `,` ou `;`, décimales `,` ou `.`), filtrage par devise, exclusion des opérations annulées/refusées (`REVERTED`, `DECLINED`, `REFUSÉ`), prise en compte des frais et du solde initial/final, dédoublonnage déterministe `rev_` et détection automatique des virements inter-comptes (ex. Crédit Agricole ↔ Revolut, Dépôt/Retrait Compte boosté).
- **Import Microsoft Money (`.qif`)** : prise en charge des exports QIF français (`Windows-1252`, dates `JJ/MM'AAAA`, virgules décimales, `Solde initial`, opérations ventilées, pointage `CX`/`C*`, virements `[Compte]`, création de comptes et catégories).
- **Mensualités, mensualisation & virements entre comptes (ponctuels ou réguliers)** : revenus et dépenses récurrents (`hebdomadaire`, `bimensuel`, `mensuel`, `trimestriel`, `annuel`, `tous les 2 ans`), bouton rapide **« Mensualiser »** depuis `/transactions` (`POST /transactions/<id>/make-recurring`) avec calcul automatique de la prochaine échéance et rattachement à l'opération source, **virements entre comptes ponctuels ou réguliers** (`Ponctuel` / `Régulier`) créant deux règles jumelées synchronisées (pause, exécution manuelle, suppression, projection et matérialisation `source='transfer'`), export/import CSV en masse et fichier modèle ([exemple_mensualites.csv](exemple_mensualites.csv)).
- **Évolution & Projections long terme** : page dédiée **Évolution** (`/evolution`) avec sélection rapide (`Aujourd'hui`, `Mois`, `3 prochains mois`, `Année`, `Personnalisé`), sélection de plage `Du / Au`, synchronisation avec le zoom souris Plotly et détail mois par mois jusqu'à plusieurs années.
- **Export graphique PDF** (`GET /reports/export-pdf`) : génération vectorielle multi-pages (A4 paysage) accessible depuis la barre latérale, le Tableau de bord et Évolution avec aperçu ou téléchargement :
  - **Revenus & Dépenses** (`Mensuel` flux journaliers + catégories, `Annuel` bilan 12 mois + tableau chiffré, ou `Rapport complet`).
  - **Évolution du solde** (courbe réel + prévisions mensualités, soldes de fin de mois et détail mensuel).
  - **Analyse & Évolution par banque** (soldes actuels, revenus/dépenses, courbes comparées et synthèse par établissement bancaire, filtrable par banque ou par compte).
- **Catégories & Budgets** : budgets mensuels, suivi de consommation, règles de mots-clés OFX.
- **Interface responsive & Progressive Web App (PWA)** : Bootstrap 5.3 + Bootstrap Icons + Plotly.js via CDN, thème clair/sombre persistant, installable nativement sur Android Chrome / mobile / desktop (`/manifest.webmanifest`, Service Worker `/sw.js` avec page hors-ligne, icônes `static/icons/` incluant `maskable` et `apple-touch-icon`, mode `standalone` sans barre d'adresse).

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

## Maintenance Woob & Synchronisation planifiée (CLI)

```bash
.venv/bin/python sync_bank.py
.venv/bin/python update_woob.py [--skip-pip]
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
- **Distinction Compte courant / Épargne** : classement de chaque compte (courant ou épargne) avec totaux distincts discrets dans le menu latéral.
- **Saut d'échéance & mise en avant des nouveaux imports** : bouton pour ignorer ponctuellement une mensualité sans la supprimer, et mise en couleur/gras des opérations nouvellement synchronisées lors de leur première consultation.
