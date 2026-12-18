import calendar
from datetime import date, timedelta
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.accounts.models import Employee
from apps.telework.models import PublicHoliday, Reservation, WeeklyRotation
from apps.telework.services.reservation_service import get_week_overview
from apps.telework.services.time_utils import FRENCH_MONTHS, FRENCH_WEEKDAYS, format_date_fr, get_now


def export_weekly_planning_pdf(week_start: date) -> BytesIO:
    """Génère un export PDF professionnel du planning hebdomadaire."""
    overview = get_week_overview(week_start)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=1.5 * cm,
        rightMargin=1.5 * cm,
        topMargin=1.4 * cm,
        bottomMargin=1.4 * cm,
        title=f"Planning télétravail - Semaine {overview['iso_week']}/{overview['iso_year']}",
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleFr",
        parent=styles["Heading1"],
        fontSize=16,
        textColor=colors.HexColor("#0F172A"),
        spaceAfter=4,
    )
    sub_style = ParagraphStyle(
        "SubFr",
        parent=styles["Normal"],
        fontSize=10,
        textColor=colors.HexColor("#475569"),
        spaceAfter=12,
    )

    pending_total = len(overview.get("pending_reservations", []))
    elements = [
        Paragraph(
            f"Smart Telework — Planning hebdomadaire (Semaine {overview['iso_week']} / {overview['iso_year']})",
            title_style,
        ),
        Paragraph(
            f"Période du {format_date_fr(overview['week_start'])} au {format_date_fr(overview['week_end'])} · "
            f"Prioritaire : {overview['rotation'].priority_employee.get_display_name()} "
            f"({overview['effective_status_label']}) · "
            + (f"{pending_total} en attente d'arbitrage · " if pending_total else "")
            + f"Généré le {get_now():%d/%m/%Y à %H:%M}",
            sub_style,
        ),
    ]

    # Matrice Collaborateurs x Jours
    header = ["Collaborateur"] + [
        f"{d['weekday_name']}\n{format_date_fr(d['date'])}" for d in overview["days"]
    ] + ["Total semaine"]
    rows = [header]

    for emp in overview["team_employees"]:
        row = [emp.get_display_name()]
        for day_info in overview["days"]:
            if day_info["is_blocked"]:
                cell = f"Férié ({day_info['holiday'].name})"
            elif any(a.employee_id == emp.pk for a in day_info["absences"]):
                cell = "Absent(e)"
            elif any(r.employee_id == emp.pk for r in day_info["reservations"]):
                cell = "Télétravail"
            elif any(r.employee_id == emp.pk for r in day_info.get("pending_reservations", [])):
                cell = "En attente (arbitrage)"
            else:
                cell = "Bureau / Libre"
            row.append(cell)
        row.append(f"{overview['employee_counts'].get(emp.pk, 0)} / {overview['weekly_limit']}")
        rows.append(row)

    occ_row = ["Occupation"] + [
        "Indisponible"
        if d["is_blocked"]
        else f"{d['occupied']} / {d['max_capacity']} ({d['remaining']} libre(s))"
        for d in overview["days"]
    ] + [f"{overview['total_confirmed']} / {overview['total_capacity']}"]
    rows.append(occ_row)

    table = Table(rows, repeatRows=1, colWidths=[4.2 * cm] + [4.1 * cm] * 5 + [3.0 * cm])
    table_style = TableStyle(
        [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("ALIGN", (1, 0), (-1, -1), "CENTER"),
            ("ALIGN", (0, 0), (0, -1), "LEFT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#F8FAFC")]),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#E2E8F0")),
            ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
            ("TOPPADDING", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ]
    )
    table.setStyle(table_style)
    elements.append(table)
    doc.build(elements)
    buffer.seek(0)
    return buffer


def export_monthly_planning_pdf(year: int, month: int) -> BytesIO:
    """Génère un export PDF mensuel des réservations et du taux d'occupation."""
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])

    reservations = list(
        Reservation.objects.filter(
            date__gte=first_day,
            date__lte=last_day,
            status=Reservation.Status.CONFIRMED,
        )
        .select_related("employee")
        .order_by("date", "employee__rotation_order", "employee__display_name")
    )
    holidays = {
        h.date: h
        for h in PublicHoliday.objects.filter(date__gte=first_day, date__lte=last_day)
    }

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=1.5 * cm,
        rightMargin=1.5 * cm,
        topMargin=1.4 * cm,
        bottomMargin=1.4 * cm,
        title=f"Planning mensuel - {FRENCH_MONTHS[month]} {year}",
    )
    styles = getSampleStyleSheet()
    elements = [
        Paragraph(
            f"Smart Telework — Rapport mensuel ({FRENCH_MONTHS[month].capitalize()} {year})",
            styles["Heading1"],
        ),
        Paragraph(
            f"Période du {format_date_fr(first_day)} au {format_date_fr(last_day)} · "
            f"Total réservations confirmées : {len(reservations)} · Généré le {get_now():%d/%m/%Y %H:%M}",
            styles["Normal"],
        ),
        Spacer(1, 12),
    ]

    by_date: dict[date, list[Reservation]] = {}
    for res in reservations:
        by_date.setdefault(res.date, []).append(res)

    rows = [["Date", "Jour", "Collaborateurs en télétravail", "Occupation"]]
    cursor = first_day
    while cursor <= last_day:
        if cursor.weekday() < 5:
            holiday = holidays.get(cursor)
            day_res = by_date.get(cursor, [])
            if holiday and holiday.is_blocking:
                names = f"Jour férié : {holiday.name}"
                occ = "Fermé"
            else:
                names = ", ".join(r.employee.get_display_name() for r in day_res) or "Aucune réservation"
                occ = f"{len(day_res)}"
            rows.append(
                [
                    format_date_fr(cursor),
                    FRENCH_WEEKDAYS[cursor.weekday()].capitalize(),
                    names,
                    occ,
                ]
            )
        cursor += timedelta(days=1)

    table = Table(rows, repeatRows=1, colWidths=[2.8 * cm, 2.8 * cm, 9.8 * cm, 2.6 * cm])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (0, 0), (1, -1), "LEFT"),
                ("ALIGN", (3, 0), (3, -1), "CENTER"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.append(table)
    doc.build(elements)
    buffer.seek(0)
    return buffer


def export_reservations_excel(
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    employee_id: int | None = None,
    status: str | None = None,
    requester=None,
) -> BytesIO:
    """Exporte vers Excel les réservations, statistiques par collaborateur, rotations et occupation."""
    from django.db.models import Q

    wb = Workbook()
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    # Feuille 1 : Réservations
    ws_res = wb.active
    ws_res.title = "Réservations"
    headers = [
        "Date",
        "Jour",
        "Semaine ISO",
        "Collaborateur",
        "Statut",
        "Créée par",
        "Créée le",
        "Annulée par",
        "Motif d'annulation",
    ]
    ws_res.append(headers)
    for cell in ws_res[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    qs = Reservation.objects.select_related("employee", "created_by", "cancelled_by").order_by(
        "-date", "employee__display_name"
    )
    is_admin = bool(requester and getattr(requester, "is_admin_role", False))
    if requester is not None and not is_admin:
        # Un collaborateur voit le planning confirmé de l'équipe et ses propres annulations uniquement
        qs = qs.filter(Q(status=Reservation.Status.CONFIRMED) | Q(employee=requester))

    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if employee_id:
        qs = qs.filter(employee_id=employee_id)
    if status:
        qs = qs.filter(status=status)

    reservations = list(qs)
    for res in reservations:
        iso_y, iso_w, _ = res.date.isocalendar()
        show_private_cancel = is_admin or (requester is not None and res.employee_id == requester.pk)
        ws_res.append(
            [
                format_date_fr(res.date),
                FRENCH_WEEKDAYS[res.date.weekday()].capitalize(),
                f"S{iso_w:02d}/{iso_y}",
                res.employee.get_display_name(),
                res.get_status_display(),
                res.created_by.get_display_name() if res.created_by else "",
                res.created_at.strftime("%d/%m/%Y %H:%M"),
                res.cancelled_by.get_display_name() if (res.cancelled_by and show_private_cancel) else "",
                res.cancellation_reason if show_private_cancel else "",
            ]
        )

    # Feuille 2 : Statistiques collaborateurs
    ws_stats = wb.create_sheet("Statistiques équipe")
    ws_stats.append(["Collaborateur", "Réservations confirmées", "Demandes en attente", "Réservations annulées", "Semaines prioritaires"])
    for cell in ws_stats[1]:
        cell.fill = header_fill
        cell.font = header_font

    employees = Employee.objects.filter(is_active=True, is_in_rotation=True).order_by(
        "rotation_order", "display_name"
    )
    for emp in employees:
        emp_res = [r for r in reservations if r.employee_id == emp.pk]
        conf_count = sum(1 for r in emp_res if r.status == Reservation.Status.CONFIRMED)
        pend_count = sum(1 for r in emp_res if r.status == Reservation.Status.PENDING)
        canc_count = sum(1 for r in emp_res if r.status == Reservation.Status.CANCELLED)
        prio_qs = WeeklyRotation.objects.filter(priority_employee=emp)
        if date_from:
            prio_qs = prio_qs.filter(week_start_date__gte=date_from - timedelta(days=7))
        if date_to:
            prio_qs = prio_qs.filter(week_start_date__lte=date_to)
        ws_stats.append([emp.get_display_name(), conf_count, pend_count, canc_count, prio_qs.count()])

    # Feuille 3 : Historique des rotations
    ws_rot = wb.create_sheet("Rotations")
    ws_rot.append(["Lundi", "Semaine ISO", "Collaborateur prioritaire", "Statut", "Correction manuelle", "Motif"])
    for cell in ws_rot[1]:
        cell.fill = header_fill
        cell.font = header_font

    rot_qs = WeeklyRotation.objects.select_related("priority_employee").order_by("-week_start_date")
    if date_from:
        rot_qs = rot_qs.filter(week_start_date__gte=date_from - timedelta(days=7))
    if date_to:
        rot_qs = rot_qs.filter(week_start_date__lte=date_to)
    for rot in rot_qs:
        ws_rot.append(
            [
                format_date_fr(rot.week_start_date),
                f"S{rot.iso_week:02d}/{rot.iso_year}",
                rot.priority_employee.get_display_name(),
                rot.get_status_display(),
                "Oui" if rot.is_manual_override else "Non",
                rot.override_reason or rot.release_reason,
            ]
        )

    # Feuille 4 : Occupation journalière
    ws_occ = wb.create_sheet("Occupation journalière")
    ws_occ.append(["Date", "Jour", "Nombre de collaborateurs", "Collaborateurs"])
    for cell in ws_occ[1]:
        cell.fill = header_fill
        cell.font = header_font

    by_date: dict[date, list[Reservation]] = {}
    for r in reservations:
        if r.status == Reservation.Status.CONFIRMED:
            by_date.setdefault(r.date, []).append(r)
    for d in sorted(by_date.keys()):
        day_list = by_date[d]
        ws_occ.append(
            [
                format_date_fr(d),
                FRENCH_WEEKDAYS[d.weekday()].capitalize(),
                len(day_list),
                ", ".join(r.employee.get_display_name() for r in day_list),
            ]
        )

    for sheet in wb.worksheets:
        for col in sheet.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            sheet.column_dimensions[col[0].column_letter].width = min(max_len + 4, 42)

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output
