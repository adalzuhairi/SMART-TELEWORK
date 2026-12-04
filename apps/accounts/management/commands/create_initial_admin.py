import getpass
import os
import sys

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

User = get_user_model()


class Command(BaseCommand):
    help = (
        "Crée le compte administrateur initial de manière sécurisée sans mot de passe codé en dur. "
        "Utilise INITIAL_ADMIN_USERNAME et INITIAL_ADMIN_PASSWORD si définis, ou demande interactivement."
    )

    def add_arguments(self, parser):
        parser.add_argument("--username", help="Nom d'utilisateur administrateur")
        parser.add_argument("--display-name", help="Nom affiché")
        parser.add_argument("--email", help="Adresse e-mail (optionnelle)")

    def handle(self, *args, **options):
        username = (
            options.get("username")
            or os.environ.get("INITIAL_ADMIN_USERNAME", "").strip()
        )
        display_name = (
            options.get("display_name")
            or os.environ.get("INITIAL_ADMIN_DISPLAY_NAME", "").strip()
        )
        email = options.get("email") or os.environ.get("INITIAL_ADMIN_EMAIL", "").strip()
        password = os.environ.get("INITIAL_ADMIN_PASSWORD", "").strip()

        if not username:
            if not sys.stdin.isatty():
                raise CommandError(
                    "INITIAL_ADMIN_USERNAME est requis en mode non interactif."
                )
            username = input("Nom d'utilisateur administrateur : ").strip()
        if not username:
            raise CommandError("Le nom d'utilisateur ne peut pas être vide.")

        if User.objects.filter(username=username).exists():
            self.stdout.write(
                self.style.WARNING(f"L'utilisateur '{username}' existe déjà.")
            )
            return

        if not password:
            if not sys.stdin.isatty():
                raise CommandError(
                    "INITIAL_ADMIN_PASSWORD est requis en mode non interactif."
                )
            password = getpass.getpass("Mot de passe administrateur : ")
            confirm = getpass.getpass("Confirmer le mot de passe : ")
            if password != confirm:
                raise CommandError("Les mots de passe ne correspondent pas.")

        try:
            validate_password(password)
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc

        admin_user = User.objects.create_superuser(
            username=username,
            email=email,
            password=password,
            display_name=display_name or username,
            role=User.Role.ADMIN,
            is_in_rotation=False,
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Administrateur '{admin_user.username}' créé avec succès."
            )
        )
