# Changelog

Toutes les modifications notables de ce projet sont documentées dans ce fichier.

Le format est basé sur [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/),
et ce projet adhère au [Gestionnaire de version sémantique (SemVer)](https://semver.org/lang/fr/).

## [0.5.0] - 2026-12-26

### Ajouté
- Déclenchement sécurisé de la mise à jour depuis l'interface web (`#modalAppUpdater`) sans exposer le socket Docker au conteneur :
  - Routes `POST /api/updater/apply` (verrou anti-doublon, statut `202` / `409`) et `GET /api/updater/status` (état `idle` / `pending` / `running` / `ok` / `error`, détection du runner hôte et dernières lignes de log).
  - Script hôte [`scripts/host_updater.sh`](scripts/host_updater.sh) (avec verrou `flock` et préservation des fichiers locaux non suivis) et exemples d'unités systemd (`webpymoney-updater.service`, `webpymoney-updater.path`).
  - Bouton **Mettre à jour maintenant**, suivi de progression en direct et repli vers la commande manuelle `git pull --ff-only origin main && docker compose up -d --build` si le runner hôte est inactif.

## [0.4.1] - 2026-12-26

### Ajouté
- Page Mensualités (`/recurring`, `templates/recurring.html`) : affichage d'un badge `N pré-liée(s)` sur chaque règle concernée avec aperçu dépliable des opérations en attente / à venir pré-liées (date, libellé, montant, écart éventuel) et exclusion des occurrences déjà couvertes dans la projection à 6 mois.

## [0.4.0] - 2026-12-26

### Ajouté
- Fichier `VERSION` comme source de vérité du numéro de version de l'application (copié dans l'image Docker).
- Affichage discret de la version actuelle (`v0.4.0`) dans l'en-tête de l'interface web (`templates/base.html`), compatible mobile et bureau.
- Service de vérification de mise à jour (`services/updater.py`) avec cache mémoire (15 min), timeout court, gestion des erreurs réseau et endpoint `GET /api/updater/check`.
- Modale de mise à jour (`#modalAppUpdater`) avec badge `MAJ` dans l'en-tête lorsqu'une version plus récente est disponible et bouton pour copier la commande Docker (`git pull && docker compose up -d --build`).

## [0.3.1] - 2026-12-26

### Modifié
- Notifications Telegram (`services/telegram_notifier.py`) : mention explicite `(pré-liée)` / `(candidate)` sur la ligne `Mensualité : ...` des opérations en attente / à venir (et `(opération pré-liée)` sur les ajouts non rapprochés), avec affichage de l'écart si notable, et suppression d'un doublon potentiel dans `upcoming_entries`.
- Projections & soldes minimum mensuels (`app.py`) : prise en compte de `pending_recurring_id` pour éviter tout double comptage entre une opération à venir pré-liée et la mensualité correspondante.

## [0.3.0] - 2026-12-26

### Ajouté
- Pré-liaison des opérations en attente / à venir vers une mensualité (`transactions.pending_recurring_id`) sans avancer prématurément l'échéance tant que l'opération n'est pas comptabilisée.
- Garde-fou d'écart de montant sur mensualités (seuils relatif `%` et absolu `€` configurables dans `/settings`) : blocage du rapprochement automatique en cas d'écart important, alerte visuelle et confirmation explicite dans la modale de rapprochement.
- Notifications Telegram (`services/telegram_notifier.py`) : indication concise des mensualités pré-liées ou candidates sur les opérations en attente / à venir, avec détail de l'écart s'il dépasse la tolérance.

### Modifié
- Telegram : affiche toujours les operations en attente / a venir dans chaque notification, meme en l'absence de nouvelle operation ajoutee.

## [Unreleased] - 2026-12-25

### Modifie
- Telegram (compte unique) : ordre chronologique Solde -> Operations/Retraits a venir -> Solde apres retrait avec alerte `🚨` integree et suppression du bandeau duplique.

## [0.2.0] - 2026-12-23

### Modifié
- Notifications Telegram (`services/telegram_notifier.py`) : refonte du formatage compact mobile (`tg-compact-v2`) avec mode condensé sur une ligne lorsqu'un seul compte est configuré sans nouvelle opération ni alerte, affichage prioritaire des alertes découvert en tête de message, regroupement des soldes à venir et résumé crédits/débits/net adapté au nombre d'opérations ajoutées.

## [0.1.0] - 2026-12-19

### Ajouté
- Application web **WebPyMoney** (Flask, SQLite3, Pandas, Plotly, Bootstrap 5) de gestion de finances personnelles multi-comptes avec tableau de bord personnalisable, solde pointé, solde minimum mensuel, capacité d'épargne et audit des virements internes.
- Synchronisation bancaire multibanques via **Woob** (Crédit Agricole régional `cragr`, multi-banques, renouvellement DSP2/SécuriPass/OTP, mise à jour intégrée et script CLI `sync_bank.py`) et via **Revolut OpenBanking DSP2** (Enable Banking).
- Imports bancaires **OFX/QFX**, **Microsoft Money (QIF)** et **Revolut CSV** (comptes courants FR/EN/legacy et épargne/Compte boosté).
- Rapprochement bancaire à 3 modes (`R`), fusion automatique des opérations en attente (`pending_`), fusion manuelle des doublons, filtre de détection des doublons, filtre rapproché/à rapprocher et mémorisation des `FITID` supprimés (`ignored_fitids`) pour bloquer leur réimport.
- Mensualités, mensualisation d'opérations existantes, virements inter-comptes ponctuels ou réguliers, fréquences personnalisées, action « Ignorer une mensualité », surbrillance des nouvelles opérations et des mensualités en retard, et lien direct depuis la liste des opérations (`Lier` / badge `Mensualité`).
- Modes de paiement contextuels (`payment_method`) selon le sens de l'opération (Revenu vs Dépense), filtrage dédié et inférence automatique.
- Notifications **Telegram** paramétrables après synchronisation (comptes suivis, soldes actuels et soldes/débits à venir, alerte découvert à venir, mention explicite `Mensualité`, date `(à venir le JJ/MM)`, alertes DSP2).
- Sauvegardes SQLite automatiques, apprentissage des catégories, corbeille/annulation des suppressions et modifications, et export/import complet de la base de données.
- Export graphique **PDF vectoriel** (revenus/dépenses, évolution du solde, analyse par banque) et support **PWA** installable (manifest, icônes, service worker).

### Modifié
- Déplacement des paramètres Telegram, des sauvegardes et de la maintenance Woob vers `/settings`.
- Amélioration de l'interface : distinction comptes courants/épargne dans le menu latéral, tri interactif sur Date et Montant, application automatique des filtres, affichage plus discret des opérations en attente et présentation côte à côte des badges `Rapproché` et `Lié`.
- Formatage mobile des notifications Telegram (badges selon la date, ligne net dédiée).
- Mise à jour du `README.md`.

### Corrigé
- Migration de `recurring_transactions` compatible avec les triggers SQLite existants.
- Lecture, inclusion dans les requêtes `SELECT`, échappement Jinja2 et filtrage dynamique des modes de paiement (`payment_method`).
- Contraste en mode sombre (badge `Auto`, sauvegardes, règles apprises) et chargement des sauvegardes/règles dans `bank_connect` et `categories`.
- Domaines régionaux Crédit Agricole (`www.ca-*.fr`), empreintes `FITID` déterministes après 2FA et messages d'erreur explicites lors du renouvellement Woob.
