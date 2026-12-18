# Smart Telework — Gestion du télétravail d'équipe

Application web full-stack construite avec **Django 5.2 LTS**, **Django REST Framework**, **PostgreSQL**, **Bootstrap 5**, **FullCalendar** et **Chart.js**, prête pour le déploiement sur **Render**.

Elle gère les réservations hebdomadaires de télétravail pour une équipe de quatre collaborateurs (**Adem, Ahmed, Julien, Karim**) avec rotation hebdomadaire équitable, fenêtre de priorité, contrôle atomique de concurrence côté PostgreSQL, journal d'audit immuable et exports PDF/Excel.

---

## 1. Fonctionnalités principales

- **Authentification & Rôles sécurisés** :
  - Deux rôles distincts : **Administrateur** et **Collaborateur**.
  - Aucun mot de passe prédéfini ou codé en dur : l'administrateur crée les comptes et génère un lien unique sécurisé permettant à chaque collaborateur de définir son propre mot de passe (ou impose le changement à la première connexion).
- **Rotation hebdomadaire équitable (`Adem → Ahmed → Julien → Karim`)** :
  - Calcul automatique à partir d'une date de référence configurable.
  - Persistance des enregistrements `WeeklyRotation` en base afin de préserver l'intégrité historique lors des modifications futures.
- **Fenêtre d'ouverture (1 semaine à l'avance) & priorité temporaire** :
  - Par défaut (`booking_open_days_before=7`), les réservations d'une semaine s'ouvrent **le lundi précédent à 00:00** et se clôturent dès le début de la semaine cible (**lundi 00:00 `Europe/Brussels`**), sauf exception administrative explicite.
  - La priorité s'exerce temporairement le lundi d'ouverture de **00:00 à 12:00** (`Europe/Brussels`, gestion automatique heure d'été/hiver).
  - Libération automatique dès que le collaborateur prioritaire atteint son quota adapté, à 12:00, en cas d'absence/congé pendant la fenêtre ou sans droit au télétravail, ou par libération manuelle.
- **Jours fériés, congés autonomes (« Mes congés ») & arbitrage équitable (`PENDING`)** :
  - Les jours fériés ne sont jamais réservables, ne sont jamais assimilés à des congés personnels et réduisent le quota hebdomadaire selon la règle configurable (`holiday_quota_policy`, par défaut `-1` jour par jour férié ouvrable) ; l'ajout d'un jour férié bloquant sur des créneaux déjà réservés requiert une décision explicite.
  - Congés autonomes : 1 jour de congé limite à 1 jour de télétravail avec jours adjacents interdits ; 2+ jours suppriment le télétravail de la semaine ; les réservations confirmées en conflit ne sont jamais supprimées automatiquement.
  - File d'arbitrage `PENDING` sur la dernière place disponible avant **J-1 à 14:00** (`Europe/Brussels`), avec commande `python manage.py settle_pending`, endpoint optionnel `POST /cron/settle-pending/` (sécurisé par `CRON_SECRET`) et bouton administrateur d'arbitrage manuel.
- **Validation stricte côté serveur & concurrence PostgreSQL** :
  - Maximum 2 jours par semaine et par collaborateur (configurable).
  - Capacité maximale de 3 collaborateurs par jour (configurable).
  - Jours ouvrables uniquement (lundi–vendredi), blocage des jours fériés et des dates passées.
  - Transactions atomiques avec verrouillage de lignes PostgreSQL (`select_for_update()` et verrou consultatif par date pour l'arbitrage) dans un ordre canonique + contraintes d'unicité partielles en base.
- **Interface SaaS moderne en français (`DD/MM/YYYY`)** :
  - Tableau de bord avec carte de priorité, compte à rebours, résumé personnel et graphiques Chart.js.
  - Planning hebdomadaire en matrice d'équipe + calendrier interactif FullCalendar.
  - Interface de réservation guidée, gestion autonome « Mes congés », Page Rotation, Journal d'audit immuable, Notifications et Centre **Aide & FAQ** (`/aide/`).
- **Administration & Reporting** :
  - Gestion des comptes, de la rotation, des limites, des absences (avec décision explicite en cas de réservations existantes), des jours fériés et des corrections exceptionnelles.
  - Exports **PDF hebdomadaire**, **PDF mensuel** et **Excel (.xlsx)** multi-feuilles.

---

## 2. Structure du projet

```text
SMART TELEWORK/
├── apps/
│   ├── accounts/          # Modèle Employee, auth, profil, middleware, create_initial_admin
│   ├── audit/             # Journal d'audit immuable (AuditLog) et notifications
│   └── telework/          # Modèles métier, services transactionnels, vues, API DRF, exports
├── scripts/
│   └── entrypoint.sh      # Migrations, collectstatic et démarrage Gunicorn
├── smart_telework/
│   ├── settings/          # base.py, dev.py, prod.py, test.py
│   ├── urls.py
│   ├── wsgi.py
│   └── asgi.py
├── static/                # Feuilles de style CSS et scripts JS
├── templates/             # Templates Django + Bootstrap 5 (FR)
├── tests/                 # Suite de tests métier, vues, exports et concurrence PostgreSQL
├── .dockerignore
├── .env.example
├── .gitignore
├── docker-compose.yml
├── Dockerfile
├── manage.py
├── Procfile
├── pytest.ini
├── render.yaml
└── requirements.txt
```

---

## 3. Installation et exécution en local

### Option A — Avec Docker Compose (PostgreSQL inclus)

```bash
docker compose up --build
```

Dans un second terminal, créez le premier administrateur :

```bash
docker compose exec web python manage.py create_initial_admin
```

Accédez ensuite à `http://localhost:8000`.

### Option B — Environnement virtuel Python local

1. **Créer et activer l'environnement virtuel** :

```bash
python -m venv .venv
# Windows PowerShell :
.\.venv\Scripts\Activate.ps1
# Linux / macOS :
source .venv/bin/activate
```

2. **Installer les dépendances** :

```bash
pip install -r requirements.txt
```

3. **Configurer les variables d'environnement** :

```bash
cp .env.example .env
```

Renseignez `SECRET_KEY` et `DATABASE_URL` (pointant vers votre base PostgreSQL locale).

4. **Appliquer les migrations et créer l'administrateur initial** :

```bash
python manage.py migrate
python manage.py create_initial_admin
```

5. **Lancer le serveur de développement** :

```bash
python manage.py runserver
```

---

## 4. Exécution des tests automatisés

### Suite complète (règles métier, vues, exports, permissions, fuseau horaire)

```bash
pytest
```

### Avec PostgreSQL (recommandé pour exécuter TEST 14 — Concurrence multi-threads)

Définissez `TEST_DATABASE_URL` vers votre instance PostgreSQL de test :

```bash
# Windows PowerShell :
$env:TEST_DATABASE_URL="postgresql://postgres:postgres@localhost:5432/smart_telework_test"
pytest

# Linux / macOS :
TEST_DATABASE_URL="postgresql://postgres:postgres@localhost:5432/smart_telework_test" pytest
```

---

## 5. Publication sur GitHub

```bash
git status
git add .
git commit -m "Initial commit: Smart Telework full-stack Django application"
git remote add origin https://github.com/<VOTRE_COMPTE>/smart-telework.git
git push -u origin main
```

---

## 6. Déploiement pas-à-pas sur Render

1. **Créer le dépôt GitHub** : créez un dépôt privé ou public sur GitHub et poussez le projet avec les commandes ci-dessus.
2. **Créer la base de données PostgreSQL sur Render** :
   - Dans Render Dashboard → **New +** → **PostgreSQL**.
   - Nommez-la par exemple `smart-telework-db`, choisissez la région (ex. Frankfurt pour la Belgique), puis créez la base.
   - Copiez l'**Internal Database URL** (ou utilisez le fichier `render.yaml` via **New + → Blueprint**).
3. **Créer le Web Service sur Render** :
   - **New +** → **Web Service** → Connectez votre dépôt GitHub.
   - Runtime : **Docker** (ou Python 3 avec le `Procfile`).
   - Health Check Path : `/health/`.
4. **Configurer les variables d'environnement** :
   - `SECRET_KEY` : générez une clé aléatoire sécurisée (50+ caractères).
   - `DEBUG` : `False`
   - `DJANGO_SETTINGS_MODULE` : `smart_telework.settings.prod`
   - `DATABASE_URL` : URL de la base PostgreSQL Render managée.
   - `ALLOWED_HOSTS` : `<votre-app>.onrender.com`
   - `CSRF_TRUSTED_ORIGINS` : `https://<votre-app>.onrender.com`
   - `TIME_ZONE` : `Europe/Brussels`
   - `LANGUAGE_CODE` : `fr-fr`
   - `SECURE_SSL_REDIRECT` : `True`
   - `SESSION_COOKIE_SECURE` : `True`
   - `CSRF_COOKIE_SECURE` : `True`
5. **Déployer avec création automatique du premier administrateur (compatible plan gratuit Render sans Shell)** :
   Ajoutez temporairement ces variables d'environnement dans Render :
   - `INITIAL_ADMIN_ENABLED=True`
   - `INITIAL_ADMIN_USERNAME` (ex. `setup-admin`, évitez `admin`)
   - `INITIAL_ADMIN_EMAIL` (votre e-mail ou un e-mail technique)
   - `INITIAL_ADMIN_PASSWORD` (mot de passe fort conforme aux règles Django, 8+ caractères non triviaux)

   L'entrypoint Docker exécute automatiquement `migrate --noinput`, `create_initial_admin --auto` (uniquement s'il n'existe aucun administrateur/superutilisateur en base), `collectstatic --noinput` et lance Gunicorn.

   *(En local avec accès terminal, vous pouvez également exécuter `python manage.py create_initial_admin`.)*

6. **Première connexion, création du compte personnel et désactivation du compte initial** :
   - Connectez-vous avec le compte initial : l'application vous impose immédiatement de définir un nouveau mot de passe et de compléter vos informations personnelles, puis vous redirige vers **Administration**.
   - Dans **Administration → Ajouter un collaborateur**, créez votre **compte administrateur personnel** (nom d'utilisateur personnel, **adresse e-mail personnelle requise**, rôle **Administrateur**).
   - Déconnectez-vous du compte initial, connectez-vous avec votre nouveau compte personnel, puis **désactivez le compte initial** dans **Administration** (ses sessions actives sont révoquées et la connexion est bloquée).
   - Dans Render, passez `INITIAL_ADMIN_ENABLED=False` (ou supprimez les variables `INITIAL_ADMIN_*`).
7. **Créer les 4 comptes collaborateurs** : depuis votre compte administrateur personnel, ouvrez **Administration → Ajouter un collaborateur**, créez **Adem**, **Ahmed**, **Julien** et **Karim** (en laissant le mot de passe vide pour générer leur lien unique d'activation personnelle).
8. **Vérifier le bon fonctionnement en production** :
   - Vérifiez `https://<votre-app>.onrender.com/health/` (doit renvoyer `{"status": "ok", "database": "connected"}`).
   - Connectez-vous avec chacun des 4 comptes, testez une réservation, l'aperçu du planning et un export PDF.
