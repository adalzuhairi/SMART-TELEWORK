from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.db import close_old_connections, connection, connections
from django.test import Client
from django.urls import reverse

from apps.accounts.models import Employee
from apps.accounts.services import bootstrap_initial_admin_from_env


@pytest.mark.django_db
def test_01_initial_admin_auto_created_from_env():
    """1. Création automatique du premier administrateur via variables d'environnement."""
    env = {
        "INITIAL_ADMIN_ENABLED": "true",
        "INITIAL_ADMIN_USERNAME": "bootstrap_admin",
        "INITIAL_ADMIN_EMAIL": "bootstrap@example.org",
        "INITIAL_ADMIN_DISPLAY_NAME": "Admin Initial",
        "INITIAL_ADMIN_PASSWORD": "VeryStrongInitPassword987!",
    }
    res = bootstrap_initial_admin_from_env(env)
    assert res.created is True
    admin = Employee.objects.get(username="bootstrap_admin")
    assert admin.is_superuser is True
    assert admin.is_staff is True
    assert admin.role == Employee.Role.ADMIN
    assert admin.is_in_rotation is False
    assert admin.must_change_password is True
    assert admin.check_password("VeryStrongInitPassword987!")


@pytest.mark.django_db
def test_02_initial_admin_skipped_if_admin_already_exists(team_setup):
    """2. Absence de création si un administrateur existe déjà."""
    env = {
        "INITIAL_ADMIN_ENABLED": "true",
        "INITIAL_ADMIN_USERNAME": "second_admin",
        "INITIAL_ADMIN_EMAIL": "second@example.org",
        "INITIAL_ADMIN_PASSWORD": "AnotherStrongPassword123!",
    }
    res = bootstrap_initial_admin_from_env(env)
    assert res.created is False
    assert not Employee.objects.filter(username="second_admin").exists()


@pytest.mark.django_db
def test_03_initial_admin_skipped_when_disabled():
    """3. Absence de création si l'initialisation est désactivée."""
    env = {
        "INITIAL_ADMIN_ENABLED": "false",
        "INITIAL_ADMIN_USERNAME": "disabled_admin",
        "INITIAL_ADMIN_PASSWORD": "StrongPassword123!",
    }
    res = bootstrap_initial_admin_from_env(env)
    assert res.created is False
    assert Employee.objects.count() == 0


@pytest.mark.django_db
def test_03b_weak_initial_password_rejected():
    """Sécurité : un mot de passe initial faible (ex. 1234 / admin) est refusé."""
    env = {
        "INITIAL_ADMIN_ENABLED": "true",
        "INITIAL_ADMIN_USERNAME": "admin",
        "INITIAL_ADMIN_PASSWORD": "1234",
    }
    res = bootstrap_initial_admin_from_env(env)
    assert res.created is False
    assert Employee.objects.count() == 0


@pytest.mark.django_db
def test_04_05_initial_admin_login_and_mandatory_password_change():
    """4 & 5. Connexion du compte initial et obligation de changer le mot de passe + redirection admin."""
    cache.clear()
    env = {
        "INITIAL_ADMIN_ENABLED": "true",
        "INITIAL_ADMIN_USERNAME": "init_admin",
        "INITIAL_ADMIN_EMAIL": "",
        "INITIAL_ADMIN_PASSWORD": "TempBootstrapPassword789!",
    }
    res = bootstrap_initial_admin_from_env(env)
    assert res.created is True

    client = Client()
    login_resp = client.post(
        reverse("accounts:login"),
        {"username": "init_admin", "password": "TempBootstrapPassword789!"},
        follow=False,
    )
    assert login_resp.status_code == 302

    # Toute navigation redirige vers le changement de mot de passe obligatoire
    dash_resp = client.get(reverse("telework:dashboard"))
    assert dash_resp.status_code == 302
    assert reverse("accounts:password_change") in dash_resp.url

    # Changement de mot de passe + infos personnelles -> redirection vers l'espace admin
    change_resp = client.post(
        reverse("accounts:password_change"),
        {
            "display_name": "Admin Initial",
            "first_name": "Initial",
            "last_name": "Setup",
            "email": "init@example.org",
            "old_password": "TempBootstrapPassword789!",
            "new_password1": "UpdatedBootstrapSecret456!",
            "new_password2": "UpdatedBootstrapSecret456!",
        },
    )
    assert change_resp.status_code == 302
    assert change_resp.url == reverse("telework:admin_dashboard")

    init_admin = Employee.objects.get(username="init_admin")
    assert init_admin.must_change_password is False
    assert init_admin.email == "init@example.org"


@pytest.mark.django_db
def test_06_07_08_09_10_11_personal_admin_and_initial_deactivation_lifecycle():
    """
    Tests 6 à 11 :
    - Création d'un administrateur personnel avec e-mail requis et droits superutilisateur
    - Vérification des permissions (non-admin bloqué)
    - Impossibilité de désactiver le dernier superutilisateur actif
    - Désactivation du compte initial après création du compte personnel
    - Invalidité immédiate des sessions du compte initial désactivé
    - Absence de réactivation / doublon après redémarrages successifs
    """
    cache.clear()
    env = {
        "INITIAL_ADMIN_ENABLED": "true",
        "INITIAL_ADMIN_USERNAME": "init_admin",
        "INITIAL_ADMIN_EMAIL": "init@example.org",
        "INITIAL_ADMIN_PASSWORD": "TempBootstrapPassword789!",
    }
    bootstrap_initial_admin_from_env(env)
    init_admin = Employee.objects.get(username="init_admin")
    init_admin.must_change_password = False
    init_admin.save(update_fields=["must_change_password"])

    init_client = Client()
    init_client.force_login(init_admin)

    # 9. Tant qu'il est le seul superutilisateur actif, impossible de le rétrograder via édition
    retro_resp = init_client.post(
        reverse("telework:admin_employee_edit", args=[init_admin.pk]),
        {
            "display_name": "Init",
            "first_name": "",
            "last_name": "",
            "email": "init@example.org",
            "job_title": "",
            "role": Employee.Role.EMPLOYEE,
            "color_hex": "#2563EB",
            "rotation_order": "",
            "is_in_rotation": False,
            "is_active": True,
        },
        follow=True,
    )
    assert retro_resp.status_code == 200
    init_admin.refresh_from_db()
    assert init_admin.is_superuser is True

    # 6. Création d'un administrateur sans e-mail refusée
    no_email_resp = init_client.post(
        reverse("telework:admin_employee_create"),
        {
            "username": "ahmed_admin",
            "display_name": "Ahmed Admin",
            "email": "",
            "role": Employee.Role.ADMIN,
            "color_hex": "#2563EB",
            "is_in_rotation": False,
            "is_active": True,
            "initial_password": "PersonalAdminSecret123!",
        },
        follow=True,
    )
    assert no_email_resp.status_code == 200
    assert not Employee.objects.filter(username="ahmed_admin").exists()

    # 6b. Création d'un collaborateur simple pour tester les permissions (7)
    init_client.post(
        reverse("telework:admin_employee_create"),
        {
            "username": "adem",
            "display_name": "Adem",
            "email": "",
            "role": Employee.Role.EMPLOYEE,
            "color_hex": "#2563EB",
            "rotation_order": 1,
            "is_in_rotation": True,
            "is_active": True,
            "initial_password": "AdemPassword123!",
        },
    )
    adem_user = Employee.objects.get(username="adem")
    adem_user.must_change_password = False
    adem_user.save(update_fields=["must_change_password"])
    emp_client = Client()
    emp_client.force_login(adem_user)
    assert emp_client.get(reverse("telework:admin_dashboard")).status_code == 403
    assert emp_client.post(reverse("telework:admin_employee_create"), {}).status_code == 403
    assert emp_client.post(reverse("telework:admin_employee_toggle", args=[init_admin.pk])).status_code == 403

    # 6c. Création du véritable administrateur personnel avec e-mail personnel
    init_client.post(
        reverse("telework:admin_employee_create"),
        {
            "username": "ahmed_admin",
            "display_name": "Ahmed",
            "first_name": "Ahmed",
            "last_name": "Admin",
            "email": "ahmed.personal@example.org",
            "role": Employee.Role.ADMIN,
            "color_hex": "#059669",
            "is_in_rotation": False,
            "is_active": True,
            "initial_password": "PersonalAdminSecret123!",
        },
    )
    personal_admin = Employee.objects.get(username="ahmed_admin")
    assert personal_admin.is_superuser is True
    assert personal_admin.is_staff is True
    assert personal_admin.role == Employee.Role.ADMIN

    # Connexion avec le compte personnel et validation première connexion
    personal_client = Client()
    personal_client.force_login(personal_admin)
    personal_client.post(
        reverse("accounts:password_change"),
        {
            "display_name": "Ahmed",
            "first_name": "Ahmed",
            "last_name": "Admin",
            "email": "ahmed.personal@example.org",
            "old_password": "PersonalAdminSecret123!",
            "new_password1": "AhmedFinalSecret987!",
            "new_password2": "AhmedFinalSecret987!",
        },
    )

    # 8. Désactivation du compte initial depuis le compte personnel
    personal_client.post(reverse("telework:admin_employee_toggle", args=[init_admin.pk]))
    init_admin.refresh_from_db()
    assert init_admin.is_active is False

    # 10. La session encore ouverte de init_client doit être immédiatement invalidée
    after_deact = init_client.get(reverse("telework:dashboard"))
    assert after_deact.status_code == 302
    assert reverse("accounts:login") in after_deact.url

    # Et le compte initial ne peut plus se connecter
    relogin = Client().post(
        reverse("accounts:login"),
        {"username": "init_admin", "password": "TempBootstrapPassword789!"},
    )
    assert relogin.status_code == 200

    # 9b. Maintenant ahmed_admin est le dernier superutilisateur actif -> impossible de le désactiver/rétrograder
    self_retro = personal_client.post(
        reverse("telework:admin_employee_edit", args=[personal_admin.pk]),
        {
            "display_name": "Ahmed",
            "first_name": "Ahmed",
            "last_name": "Admin",
            "email": "ahmed.personal@example.org",
            "job_title": "",
            "role": Employee.Role.ADMIN,
            "color_hex": "#059669",
            "rotation_order": "",
            "is_in_rotation": False,
            "is_active": False,
        },
        follow=True,
    )
    assert self_retro.status_code == 200
    personal_admin.refresh_from_db()
    assert personal_admin.is_active is True

    # 11. Redémarrages multiples avec les mêmes variables d'env : aucun doublon ni réactivation de init_admin
    for _ in range(3):
        r = bootstrap_initial_admin_from_env(env)
        assert r.created is False
    init_admin.refresh_from_db()
    assert init_admin.is_active is False
    assert Employee.objects.filter(username="init_admin").count() == 1


@pytest.mark.django_db
def test_login_rate_limiting_blocks_repeated_failures(team_setup):
    """Sécurité : bloque temporairement les tentatives répétées de connexion erronées."""
    cache.clear()
    client = Client()
    for _ in range(5):
        resp = client.post(
            reverse("accounts:login"),
            {"username": "adem", "password": "WrongPassword!"},
        )
        assert resp.status_code == 200

    blocked = client.post(
        reverse("accounts:login"),
        {"username": "adem", "password": "AdemStrongPassword123!"},
    )
    assert blocked.status_code == 429
    cache.clear()


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="TEST 12 exige PostgreSQL pour valider le verrou consultatif pg_advisory_xact_lock.",
)
def test_12_concurrent_initial_admin_bootstrap_postgresql():
    """12. Protection contre la création concurrente du premier administrateur sur PostgreSQL."""
    env = {
        "INITIAL_ADMIN_ENABLED": "true",
        "INITIAL_ADMIN_USERNAME": "concurrent_init_admin",
        "INITIAL_ADMIN_EMAIL": "init@example.org",
        "INITIAL_ADMIN_PASSWORD": "ConcurrentStrongPassword999!",
    }
    barrier = Barrier(4)

    def run_bootstrap():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            res = bootstrap_initial_admin_from_env(env)
            return res.created
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result() for f in [pool.submit(run_bootstrap) for _ in range(4)]]

    assert results.count(True) == 1
    assert results.count(False) == 3
    assert Employee.objects.filter(username="concurrent_init_admin").count() == 1
