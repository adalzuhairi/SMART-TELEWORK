from datetime import date

from django.core.management.base import BaseCommand, CommandError

from apps.telework.models import Reservation
from apps.telework.services import settle_pending_reservations_for_date
from apps.telework.services.time_utils import format_date_fr, get_now


class Command(BaseCommand):
    help = (
        "Exécute le règlement d'arbitrage équitable pour toutes les demandes PENDING "
        "ayant atteint leur échéance (ou pour une date spécifique avec --date / --force)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            dest="target_date",
            help="Date cible au format YYYY-MM-DD (optionnel).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Forcer l'arbitrage même si l'échéance n'est pas encore atteinte.",
        )

    def handle(self, *args, **options):
        now = get_now()
        force = bool(options.get("force"))
        raw_date = (options.get("target_date") or "").strip()

        if raw_date:
            try:
                dates = [date.fromisoformat(raw_date)]
            except ValueError as exc:
                raise CommandError("Format de date invalide. Utilisez YYYY-MM-DD.") from exc
        else:
            dates = list(
                Reservation.objects.filter(status=Reservation.Status.PENDING)
                .values_list("date", flat=True)
                .distinct()
                .order_by("date")
            )

        if not dates:
            self.stdout.write("Aucune demande en attente d'arbitrage.")
            return

        settled_count = 0
        promoted_total = 0
        rejected_total = 0
        for d in dates:
            res = settle_pending_reservations_for_date(d, now=now, force=force)
            if res["settled"]:
                settled_count += 1
                promoted_total += len(res["promoted"])
                rejected_total += len(res["rejected"])
                self.stdout.write(
                    f"[{format_date_fr(d)}] Arbitrage effectué : "
                    f"{len(res['promoted'])} confirmée(s), {len(res['rejected'])} écartée(s)."
                )

        if settled_count == 0:
            self.stdout.write("Aucune date n'avait encore atteint son échéance d'arbitrage.")
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Terminé : {settled_count} journée(s) arbitrée(s) "
                    f"({promoted_total} promue(s), {rejected_total} rejetée(s))."
                )
            )
