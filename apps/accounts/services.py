import logging
import os
from dataclasses import dataclass

from django.contrib.auth.password_validation import validate_password
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import Employee
from apps.audit.models import AuditLog
from apps.audit.services import record_audit

logger = logging.getLogger(__name__)

# Clé fixe entière 64 bits pour verrou consultatif PostgreSQL lors du bootstrap initial
_INITIAL_ADMIN_PG_LOCK_ID = 7492018351924
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60


class AccountRuleError(Exception):
    """Erreur métier / sécurité liée à la gestion des comptes."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class BootstrapResult:
    created: bool
    reason: str
    admin_user: Employee | None = None


def _is_truthy(value: str | None) -> bool:
    if not value:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on", "oui"}


def bootstrap_initial_admin_from_env(environ: dict | None = None) -> BootstrapResult:
    """
    Crée le premier compte administrateur de façon idempotente et sûre en concurrence
    à partir des variables d'environnement uniquement.

    - Ne crée jamais rien si INITIAL_ADMIN_ENABLED n'est pas activé.
    - Ne crée jamais rien si un administrateur/superutilisateur existe déjà (même désactivé).
    - Ne réactive jamais un compte initial déjà désactivé.
    - Utilise un verrou consultatif PostgreSQL + transaction atomique.
    """
    env = environ if environ is not None else os.environ

    if not _is_truthy(env.get("INITIAL_ADMIN_ENABLED")):
        return BootstrapResult(
            created=False,
            reason="INITIAL_ADMIN_ENABLED désactivé.",
        )

    username = (env.get("INITIAL_ADMIN_USERNAME") or "").strip()
    email = (env.get("INITIAL_ADMIN_EMAIL") or "").strip()
    display_name = (env.get("INITIAL_ADMIN_DISPLAY_NAME") or "").strip()
    password = env.get("INITIAL_ADMIN_PASSWORD") or ""

    if not username or not password:
        logger.error(
            "INITIAL_ADMIN_ENABLED est actif mais INITIAL_ADMIN_USERNAME ou INITIAL_ADMIN_PASSWORD est manquant."
        )
        return BootstrapResult(
            created=False,
            reason="Variables INITIAL_ADMIN_USERNAME / INITIAL_ADMIN_PASSWORD manquantes.",
        )

    try:
        validate_password(password)
    except ValidationError as exc:
        logger.error(
            "Mot de passe initial refusé par la politique de sécurité Django : %s",
            "; ".join(exc.messages),
        )
        return BootstrapResult(
            created=False,
            reason="Mot de passe initial non conforme aux validateurs de sécurité.",
        )

    try:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_INITIAL_ADMIN_PG_LOCK_ID])

            # Vérifie s'il existe déjà un superutilisateur ou un administrateur (actif ou non)
            if Employee.objects.filter(
                Q(is_superuser=True) | Q(role=Employee.Role.ADMIN)
            ).exists():
                return BootstrapResult(
                    created=False,
                    reason="Un compte administrateur existe déjà dans la base de données.",
                )

            # Vérifie également l'absence d'un compte portant déjà cet identifiant
            if Employee.objects.filter(username=username).exists():
                return BootstrapResult(
                    created=False,
                    reason=f"L'utilisateur '{username}' existe déjà.",
                )

            admin_user = Employee.objects.create_superuser(
                username=username,
                email=email,
                password=password,
                display_name=display_name or username,
                role=Employee.Role.ADMIN,
                is_staff=True,
                is_superuser=True,
                is_in_rotation=False,
                must_change_password=True,
            )

            record_audit(
                actor=None,
                action=AuditLog.Action.EMPLOYEE_CREATED,
                target_type="Employee",
                target_id=str(admin_user.pk),
                target_employee=admin_user,
                new_status="ACTIVE",
                details=(
                    f"Compte administrateur initial '{admin_user.username}' "
                    "créé automatiquement au démarrage (changement de mot de passe requis)."
                ),
            )
            logger.info(
                "Compte administrateur initial '%s' créé avec succès.",
                admin_user.username,
            )
            return BootstrapResult(
                created=True,
                reason="Compte administrateur initial créé.",
                admin_user=admin_user,
            )
    except IntegrityError:
        return BootstrapResult(
            created=False,
            reason="Création concurrente interceptée : un compte existe déjà.",
        )


def invalidate_user_sessions(user: Employee) -> int:
    """Supprime toutes les sessions actives en base de données pour un utilisateur donné."""
    deleted_count = 0
    target_id = str(user.pk)
    active_sessions = Session.objects.filter(expire_date__gte=timezone.now())
    session_keys_to_delete = []
    for session in active_sessions.iterator():
        try:
            data = session.get_decoded()
        except Exception:
            continue
        if str(data.get("_auth_user_id")) == target_id:
            session_keys_to_delete.append(session.session_key)

    if session_keys_to_delete:
        deleted_count, _ = Session.objects.filter(
            session_key__in=session_keys_to_delete
        ).delete()
    return deleted_count


def ensure_not_last_active_superuser_removed(
    target_user: Employee,
    *,
    new_is_active: bool,
    new_is_superuser: bool,
    was_active_superuser: bool | None = None,
) -> None:
    """
    Vérifie sous verrou transactionnel qu'au moins un autre superutilisateur actif reste disponible
    si l'opération désactive ou rétrograde target_user.
    """
    is_currently_active_superuser = (
        was_active_superuser
        if was_active_superuser is not None
        else (target_user.is_superuser and target_user.is_active)
    )
    if not is_currently_active_superuser:
        return
    if new_is_active and new_is_superuser:
        return

    other_active_superusers = (
        Employee.objects.select_for_update()
        .filter(is_superuser=True, is_active=True)
        .exclude(pk=target_user.pk)
    )
    if not other_active_superusers.exists():
        raise AccountRuleError(
            "LAST_SUPERUSER",
            "Opération refusée : impossible de désactiver ou rétrograder le dernier superutilisateur actif.",
        )


def toggle_employee_active_status(
    *,
    target_user: Employee,
    actor: Employee,
) -> Employee:
    """Active ou désactive un compte collaborateur/administrateur en toute sécurité."""
    if not actor.is_admin_role:
        raise AccountRuleError("UNAUTHORIZED", "Action réservée aux administrateurs.")

    if target_user.pk == actor.pk:
        raise AccountRuleError(
            "SELF_DEACTIVATION",
            "Vous ne pouvez pas désactiver votre propre compte.",
        )

    with transaction.atomic():
        locked_target = Employee.objects.select_for_update().get(pk=target_user.pk)
        prev_state = locked_target.is_active
        next_state = not prev_state

        ensure_not_last_active_superuser_removed(
            locked_target,
            new_is_active=next_state,
            new_is_superuser=locked_target.is_superuser,
        )

        locked_target.is_active = next_state
        locked_target.save(update_fields=["is_active"])

        sessions_removed = 0
        if not next_state:
            sessions_removed = invalidate_user_sessions(locked_target)

        record_audit(
            actor=actor,
            action=(
                AuditLog.Action.EMPLOYEE_DEACTIVATED
                if not next_state
                else AuditLog.Action.EMPLOYEE_UPDATED
            ),
            target_type="Employee",
            target_id=str(locked_target.pk),
            target_employee=locked_target,
            previous_status="ACTIVE" if prev_state else "INACTIVE",
            new_status="ACTIVE" if next_state else "INACTIVE",
            details=(
                f"Compte {'activé' if next_state else 'désactivé'} par "
                f"{actor.get_display_name()}"
                + (
                    f" ({sessions_removed} session(s) invalidée(s))."
                    if not next_state
                    else "."
                )
            ),
        )

    return locked_target


def _login_cache_key(request, username: str) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    ip = forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR", "unknown")
    clean_user = (username or "").strip().lower()
    return f"st_login_fail:{ip}:{clean_user}"


def is_login_rate_limited(request, username: str) -> bool:
    key = _login_cache_key(request, username)
    attempts = cache.get(key, 0)
    return attempts >= LOGIN_MAX_ATTEMPTS


def record_failed_login(request, username: str) -> int:
    key = _login_cache_key(request, username)
    attempts = cache.get(key, 0) + 1
    cache.set(key, attempts, timeout=LOGIN_LOCKOUT_SECONDS)
    return attempts


def clear_login_failures(request, username: str) -> None:
    key = _login_cache_key(request, username)
    cache.delete(key)
