from __future__ import annotations

from dataclasses import dataclass
import datetime
from email.message import EmailMessage
from email.utils import formatdate
import smtplib

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import desc, or_, select
from sqlalchemy.orm import Session, selectinload

from ..auth import admin_required
from ..db import get_db
from ..forms import (
    CleanupBankDataForm,
    GenerateRenewalsForm,
    MarkPaidForm,
    SendPrenotifyForm,
    SepaExportForm,
)
from ..helpers.sepa import (
    SepaCreditor,
    SepaDirectDebitTx,
    build_pain008_xml,
    default_collection_date,
)
from ..models import Member, Recording, Subscription

bp = Blueprint("admin", __name__, url_prefix="/member/admin")


@dataclass
class OpenSubscriptionItem:
    subscription: Subscription
    member: Member
    mandate_id: str
    signature_date: datetime.date


@dataclass
class OpenRecordingItem:
    recording: Recording
    member: Member
    mandate_id: str
    signature_date: datetime.date
    recording_slug: str
    title: str


@dataclass
class BillingSnapshot:
    billing_year: int
    active_subscribers: list[Member]
    eligible_renewals: list[tuple[Member, datetime.date]]
    open_frst: list[OpenSubscriptionItem]
    open_rcur: list[OpenSubscriptionItem]
    open_recordings: list[OpenRecordingItem]
    cleanable_subscriptions: list[tuple[Member, datetime.datetime]]
    cleanable_recordings: list[Recording]
    recent_paid_subs: list[Subscription]
    recent_paid_recs: list[Recording]


@dataclass
class PrenotificationPreview:
    member: Member
    recipient_email: str
    lines: list[str]
    total_eur: int
    subject: str
    body: str


def _get_creditor() -> SepaCreditor:
    cfg = current_app.config
    return SepaCreditor(
        name=cfg["SEPA_CREDITOR_NAME"],
        iban=cfg["SEPA_CREDITOR_IBAN"],
        bic=cfg["SEPA_CREDITOR_BIC"],
        creditor_id=cfg["SEPA_CREDITOR_ID"],
    )


def _load_billing_snapshot(session: Session, billing_year: int) -> BillingSnapshot:
    all_subs = session.scalars(
        select(Subscription)
        .options(selectinload(Subscription.member))
        .order_by(Subscription.created, Subscription.id)
    ).all()

    subs_by_member: dict[int, list[Subscription]] = {}
    for sub in all_subs:
        subs_by_member.setdefault(sub.member_id, []).append(sub)

    open_frst: list[OpenSubscriptionItem] = []
    open_rcur: list[OpenSubscriptionItem] = []
    for sub in all_subs:
        if sub.payed is not None:
            continue
        earliest = subs_by_member[sub.member_id][0]
        mandate_id = f"m{sub.member_id}-abo"
        if sub.id == earliest.id:
            open_frst.append(
                OpenSubscriptionItem(
                    subscription=sub,
                    member=sub.member,
                    mandate_id=mandate_id,
                    signature_date=sub.created.date(),
                )
            )
        else:
            open_rcur.append(
                OpenSubscriptionItem(
                    subscription=sub,
                    member=sub.member,
                    mandate_id=mandate_id,
                    signature_date=earliest.created.date(),
                )
            )

    raw_active_subscribers = session.scalars(
        select(Member)
        .where(Member.subscription_active.is_(True))
        .order_by(Member.lastname, Member.firstname, Member.id)
    ).all()
    active_subscribers = [
        m
        for m in raw_active_subscribers
        if subs_by_member.get(m.id) and (m.subscription_iban or "").strip()
    ]

    eligible_renewals: list[tuple[Member, datetime.date]] = []
    for member in active_subscribers:
        m_subs = subs_by_member.get(member.id, [])
        if not m_subs or not (member.subscription_iban or "").strip():
            continue
        earliest_dt = m_subs[0].created
        if earliest_dt.year >= billing_year:
            continue
        if any(s.payed is None for s in m_subs):
            continue
        if any(s.created.year == billing_year for s in m_subs):
            continue
        if len(m_subs) >= (billing_year - earliest_dt.year + 1):
            continue
        eligible_renewals.append((member, earliest_dt.date()))

    raw_open_recs = session.scalars(
        select(Recording)
        .options(selectinload(Recording.member), selectinload(Recording.tag))
        .where(Recording.payed.is_(None))
        .order_by(Recording.created, Recording.id)
    ).all()

    open_recordings: list[OpenRecordingItem] = []
    for rec in raw_open_recs:
        slug = rec.tag.name.strip().lower()
        title = (rec.tag.description or rec.tag.name).split(" (")[0]
        open_recordings.append(
            OpenRecordingItem(
                recording=rec,
                member=rec.member,
                mandate_id=f"m{rec.member_id}-cd-{slug}",
                signature_date=rec.created.date(),
                recording_slug=slug,
                title=title,
            )
        )

    retention_days = int(current_app.config.get("BANK_CLEANUP_RETENTION_DAYS", 14))
    cleanup_cutoff = datetime.datetime.now() - datetime.timedelta(days=retention_days)

    cleanable_subscriptions: list[tuple[Member, datetime.datetime]] = []
    for m_subs in subs_by_member.values():
        sub_member = m_subs[0].member
        if sub_member.subscription_active:
            continue
        if any(s.payed is None for s in m_subs):
            continue
        last_payed = max(s.payed for s in m_subs if s.payed is not None)
        if last_payed > cleanup_cutoff:
            continue
        has_bank = bool(
            (sub_member.subscription_holder or "").strip()
            or (sub_member.subscription_iban or "").strip()
            or (sub_member.subscription_bic or "").strip()
        )
        if not has_bank:
            continue
        cleanable_subscriptions.append((sub_member, last_payed))
    cleanable_subscriptions.sort(
        key=lambda item: (item[0].lastname, item[0].firstname, item[0].id)
    )

    cleanable_recordings = list(
        session.scalars(
            select(Recording)
            .options(selectinload(Recording.member), selectinload(Recording.tag))
            .where(
                Recording.payed.is_not(None),
                Recording.payed <= cleanup_cutoff,
                or_(
                    Recording.account_holder != "",
                    Recording.account_iban != "",
                    Recording.account_bic != "",
                ),
            )
            .order_by(Recording.payed, Recording.id)
        ).all()
    )

    recent_paid_subs = list(
        session.scalars(
            select(Subscription)
            .options(selectinload(Subscription.member))
            .where(Subscription.payed.is_not(None))
            .order_by(desc(Subscription.payed), desc(Subscription.id))
            .limit(15)
        ).all()
    )
    recent_paid_recs = list(
        session.scalars(
            select(Recording)
            .options(selectinload(Recording.member), selectinload(Recording.tag))
            .where(Recording.payed.is_not(None))
            .order_by(desc(Recording.payed), desc(Recording.id))
            .limit(15)
        ).all()
    )

    return BillingSnapshot(
        billing_year=billing_year,
        active_subscribers=active_subscribers,
        eligible_renewals=eligible_renewals,
        open_frst=open_frst,
        open_rcur=open_rcur,
        open_recordings=open_recordings,
        cleanable_subscriptions=cleanable_subscriptions,
        cleanable_recordings=cleanable_recordings,
        recent_paid_subs=recent_paid_subs,
        recent_paid_recs=recent_paid_recs,
    )


def _parse_collection_date(raw: str | None) -> datetime.date:
    if raw:
        try:
            return datetime.date.fromisoformat(raw)
        except ValueError:
            pass
    return default_collection_date()


def _parse_billing_year(raw: str | None) -> int:
    if raw:
        try:
            yr = int(raw)
            if 2020 <= yr <= 2100:
                return yr
        except ValueError:
            pass
    return datetime.date.today().year


PERSONAL_EMAIL_CLOSING = (
    "Liebe Grüße\n"
    "\n"
    "\n"
    "André\n"
    "\n"
    "-- \n"
    r"by   _ _      _" "\n"
    r"    / \ \    / )" "\n"
    r"   / _ \ \/\/ /   André Wobst, info@schwaebischer-oratorienchor.de" "\n"
    r"  (_/ \_)_/\_/    Ulmer Straße 248, 86156 Augsburg, 0160 9380 4217" "\n"
)


def _build_prenotifications(
    snapshot: BillingSnapshot,
    collection_date: datetime.date,
    creditor: SepaCreditor,
) -> list[PrenotificationPreview]:
    grouped: dict[int, tuple[Member, list[tuple[str, int, str]]]] = {}

    for item in snapshot.open_frst:
        desc_line = "Aufnahmen-Abonnement (Erstbeitrag)"
        grouped.setdefault(item.member.id, (item.member, []))[1].append(
            (desc_line, item.subscription.amount, item.mandate_id)
        )

    for item in snapshot.open_rcur:
        desc_line = "Aufnahmen-Abonnement (Jahresbeitrag)"
        grouped.setdefault(item.member.id, (item.member, []))[1].append(
            (desc_line, item.subscription.amount, item.mandate_id)
        )

    for item in snapshot.open_recordings:
        desc_line = f"Konzertaufnahme {item.title}"
        grouped.setdefault(item.member.id, (item.member, []))[1].append(
            (desc_line, item.recording.amount, item.mandate_id)
        )

    previews: list[PrenotificationPreview] = []
    coll_str = collection_date.strftime("%d.%m.%Y")
    for _, (member, entries) in sorted(
        grouped.items(), key=lambda kv: (kv[1][0].lastname, kv[1][0].firstname, kv[0])
    ):
        total = sum(e[1] for e in entries)
        item_lines = [
            f"- {label}: {amt:.2f} EUR (Mandatsreferenz: {mandate})"
            for label, amt, mandate in entries
        ]
        salutation = f"Liebe {member.firstname}," if member.gender == "female" else f"Lieber {member.firstname},"
        subject = "Schwäbischer Oratorienchor: Ankündigung SEPA-Lastschrift Aufnahmen"
        body = (
            f"{salutation}\n\n"
            f"für Deine Aufnahmen-Bestellung bzw. Dein Aufnahmen-Abonnement beim "
            f"Schwäbischen Oratorienchor ziehen wir zum Fälligkeitstag {coll_str} "
            f"folgende SEPA-Basislastschrift(en) ein:\n\n"
            + "\n".join(item_lines)
            + f"\n\nGesamtbetrag: {total:.2f} EUR\n"
            f"Gläubiger-Identifikationsnummer: {creditor.creditor_id}\n"
            f"Zahlungsempfänger: {creditor.name}\n\n"
            + PERSONAL_EMAIL_CLOSING
        )
        previews.append(
            PrenotificationPreview(
                member=member,
                recipient_email=(member.email or "").strip(),
                lines=item_lines,
                total_eur=total,
                subject=subject,
                body=body,
            )
        )
    return previews


@bp.route("/recordings.html")
@admin_required
def recordings_billing() -> str:
    billing_year = _parse_billing_year(request.args.get("year"))
    coll_date = _parse_collection_date(request.args.get("collection_date"))

    session = get_db()
    snapshot = _load_billing_snapshot(session, billing_year)

    renewals_form = GenerateRenewalsForm(billing_year=billing_year)
    sepa_form = SepaExportForm(collection_date=coll_date)
    cleanup_form = CleanupBankDataForm()
    today_stamp = datetime.date.today().strftime("%Y%m%d")

    return render_template(
        "admin/recordings.html",
        snapshot=snapshot,
        creditor=_get_creditor(),
        renewals_form=renewals_form,
        sepa_form=sepa_form,
        cleanup_form=cleanup_form,
        collection_date=coll_date,
        today_stamp=today_stamp,
        annual_amount=current_app.config["SUBSCRIPTION_ANNUAL"],
        retention_days=int(
            current_app.config.get("BANK_CLEANUP_RETENTION_DAYS", 14)
        ),
    )


@bp.route("/recordings/renewals.html", methods=["POST"])
@admin_required
def recordings_generate_renewals() -> Response:
    form = GenerateRenewalsForm()
    if not form.validate_on_submit():
        flash("Ungültiges Abrechnungsjahr für die Jahresbeiträge.", "danger")
        return redirect(url_for("admin.recordings_billing"))

    billing_year = int(form.billing_year.data)
    session = get_db()
    snapshot = _load_billing_snapshot(session, billing_year)
    annual_amount = int(current_app.config["SUBSCRIPTION_ANNUAL"])
    now = datetime.datetime.now()

    if not snapshot.eligible_renewals:
        flash(
            f"Für {billing_year} liegen bereits alle Jahresbeiträge der Bestands-Abos vor.",
            "info",
        )
        return redirect(url_for("admin.recordings_billing", year=billing_year))

    for member, _ in snapshot.eligible_renewals:
        session.add(
            Subscription(
                member_id=member.id,
                amount=annual_amount,
                created=now,
                payed=None,
            )
        )
    session.commit()
    count = len(snapshot.eligible_renewals)
    flash(
        f"{count} Jahresbeiträge à {annual_amount} € (gesamt {count * annual_amount} €) "
        f"für {billing_year} angelegt.",
        "success",
    )
    return redirect(url_for("admin.recordings_billing", year=billing_year))


@bp.route("/recordings/sepa.xml", methods=["POST"])
@admin_required
def recordings_sepa_xml() -> Response:
    form = SepaExportForm()
    batch = request.form.get("download_batch", "").strip()
    if not form.validate_on_submit() or batch not in ("frst", "rcur", "recording"):
        flash("Bitte ein gültiges Fälligkeitsdatum und Lastschrift-Paket wählen.", "danger")
        return redirect(url_for("admin.recordings_billing"))

    coll_date: datetime.date = form.collection_date.data
    session = get_db()
    snapshot = _load_billing_snapshot(session, datetime.date.today().year)
    now = datetime.datetime.now()
    stamp = now.strftime("%Y%m%d")

    if batch == "frst":
        msg_id = "soc cd abo frst"
        seq_tp = "FRST"
        filename = f"subscription_frst_{stamp}.xml"
        txs = [
            SepaDirectDebitTx(
                end_to_end_id=item.mandate_id,
                mandate_id=item.mandate_id,
                signature_date=item.signature_date,
                amount_eur=item.subscription.amount,
                debtor_name=item.member.subscription_holder or "",
                debtor_iban=item.member.subscription_iban or "",
                debtor_bic=item.member.subscription_bic or "",
                remittance_info=f"soc {item.mandate_id}",
            )
            for item in snapshot.open_frst
        ]
    elif batch == "rcur":
        msg_id = "soc cd abo rcur"
        seq_tp = "RCUR"
        filename = f"subscription_rcur_{stamp}.xml"
        txs = [
            SepaDirectDebitTx(
                end_to_end_id=item.mandate_id,
                mandate_id=item.mandate_id,
                signature_date=item.signature_date,
                amount_eur=item.subscription.amount,
                debtor_name=item.member.subscription_holder or "",
                debtor_iban=item.member.subscription_iban or "",
                debtor_bic=item.member.subscription_bic or "",
                remittance_info=f"soc {item.mandate_id}",
            )
            for item in snapshot.open_rcur
        ]
    else:
        msg_id = "soc cd"
        seq_tp = "OOFF"
        filename = f"recording_{stamp}.xml"
        txs = [
            SepaDirectDebitTx(
                end_to_end_id=item.mandate_id,
                mandate_id=item.mandate_id,
                signature_date=item.signature_date,
                amount_eur=item.recording.amount,
                debtor_name=item.recording.account_holder or "",
                debtor_iban=item.recording.account_iban or "",
                debtor_bic=item.recording.account_bic or "",
                remittance_info=f"soc {item.mandate_id}",
            )
            for item in snapshot.open_recordings
        ]

    if not txs:
        flash("Keine offenen Positionen in diesem Lastschrift-Paket vorhanden.", "warning")
        return redirect(
            url_for(
                "admin.recordings_billing",
                collection_date=coll_date.isoformat(),
            )
        )

    try:
        xml_bytes = build_pain008_xml(
            msg_id=msg_id,
            seq_tp=seq_tp,
            collection_date=coll_date,
            creditor=_get_creditor(),
            transactions=txs,
            created_at=now,
        )
    except ValueError as exc:
        flash(f"SEPA-XML konnte nicht erzeugt werden: {exc}", "danger")
        return redirect(
            url_for(
                "admin.recordings_billing",
                collection_date=coll_date.isoformat(),
            )
        )

    return Response(
        xml_bytes,
        mimetype="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@bp.route("/recordings/mark-paid.html", methods=["POST"])
@admin_required
def recordings_mark_paid() -> Response:
    form = MarkPaidForm()
    if not form.validate_on_submit():
        flash(
            "Bitte ein gültiges Fälligkeitsdatum und Lastschrift-Paket zum Verbuchen angeben.",
            "danger",
        )
        return redirect(url_for("admin.recordings_billing"))

    batch = form.batch.data
    coll_date: datetime.date = form.collection_date.data
    paid_at = datetime.datetime.combine(
        coll_date, datetime.datetime.now().time()
    )
    session = get_db()
    snapshot = _load_billing_snapshot(session, datetime.date.today().year)
    marked = 0

    if batch == "frst":
        for item in snapshot.open_frst:
            item.subscription.payed = paid_at
            marked += 1
    elif batch == "rcur":
        for item in snapshot.open_rcur:
            item.subscription.payed = paid_at
            marked += 1
    elif batch == "recording":
        for item in snapshot.open_recordings:
            item.recording.payed = paid_at
            marked += 1

    session.commit()
    if marked:
        flash(
            f"{marked} Lastschrift-Position(en) zum {coll_date.strftime('%d.%m.%Y')} "
            "als eingezogen markiert.",
            "success",
        )
    else:
        flash("Keine offenen Positionen zum Markieren vorhanden.", "info")
    return redirect(
        url_for(
            "admin.recordings_billing",
            collection_date=coll_date.isoformat(),
        )
    )


@bp.route("/recordings/cleanup.html", methods=["POST"])
@admin_required
def recordings_cleanup_bank_data() -> Response:
    form = CleanupBankDataForm()
    if not form.validate_on_submit():
        flash("Ungültige Aufräum-Aktion.", "danger")
        return redirect(url_for("admin.recordings_billing"))

    target = form.target.data
    session = get_db()
    snapshot = _load_billing_snapshot(session, datetime.date.today().year)
    cleaned = 0

    if target == "recordings":
        for rec in snapshot.cleanable_recordings:
            rec.account_holder = ""
            rec.account_iban = ""
            rec.account_bic = ""
            cleaned += 1
        session.commit()
        if cleaned:
            flash(
                f"Alte Bankdaten bei {cleaned} abgeschlossenen Einzelkauf-Position(en) gelöscht.",
                "success",
            )
        else:
            flash("Keine zu löschenden Bankdaten bei Einzelkäufen vorhanden.", "info")
    elif target == "subscriptions":
        for sub_member, _ in snapshot.cleanable_subscriptions:
            sub_member.subscription_holder = None
            sub_member.subscription_iban = None
            sub_member.subscription_bic = None
            cleaned += 1
        session.commit()
        if cleaned:
            flash(
                f"Alte Bankdaten bei {cleaned} beendeten Abonnement(s) gelöscht.",
                "success",
            )
        else:
            flash("Keine zu löschenden Bankdaten bei Abonnements vorhanden.", "info")

    return redirect(url_for("admin.recordings_billing"))


@bp.route("/recordings/prenotify.html", methods=["GET", "POST"])
@admin_required
def recordings_prenotify():
    session = get_db()
    snapshot = _load_billing_snapshot(session, datetime.date.today().year)
    creditor = _get_creditor()

    if request.method == "POST":
        form = SendPrenotifyForm()
        if form.validate_on_submit():
            coll_date: datetime.date = form.collection_date.data
            previews = _build_prenotifications(snapshot, coll_date, creditor)
            with_email = [p for p in previews if p.recipient_email]
            if not with_email:
                flash("Keine offenen Lastschriften mit E-Mail-Adresse vorhanden.", "warning")
                return redirect(
                    url_for(
                        "admin.recordings_prenotify",
                        collection_date=coll_date.isoformat(),
                    )
                )

            if current_app.config.get("DEV", True):
                flash(
                    f"DEV-Modus aktiv: Versand von {len(with_email)} SEPA-Vorabankündigungs-E-Mail(s) "
                    f"(Fälligkeit {coll_date.strftime('%d.%m.%Y')}) erfolgreich simuliert (kein SMTP-Versand).",
                    "info",
                )
            else:
                from_addr = current_app.config["FROM_EMAIL"]
                with smtplib.SMTP("localhost") as smtp:
                    for p in with_email:
                        recipients = [
                            addr.strip()
                            for addr in p.recipient_email.split(",")
                            if addr.strip()
                        ]
                        msg = EmailMessage()
                        msg["Subject"] = p.subject
                        msg["From"] = from_addr
                        msg["To"] = ", ".join(recipients)
                        msg["Date"] = formatdate(localtime=True)
                        msg.set_content(p.body)
                        smtp.send_message(msg, from_addr=from_addr, to_addrs=recipients)
                flash(
                    f"{len(with_email)} SEPA-Vorabankündigungs-E-Mail(s) versendet.",
                    "success",
                )
            return redirect(
                url_for(
                    "admin.recordings_prenotify",
                    collection_date=coll_date.isoformat(),
                )
            )
        coll_date = default_collection_date()
    else:
        coll_date = _parse_collection_date(request.args.get("collection_date"))
        form = SendPrenotifyForm(collection_date=coll_date)

    previews = _build_prenotifications(snapshot, coll_date, creditor)
    return render_template(
        "admin/prenotify.html",
        form=form,
        previews=previews,
        collection_date=coll_date,
        dev_mode=current_app.config.get("DEV", True),
    )


@bp.route("/")
@bp.route("/index.html")
@admin_required
def admin_index() -> Response:
    return redirect(url_for("admin.members_placeholder"))


@bp.route("/members.html")
@admin_required
def members_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Mitgliederverwaltung",
        heading="Mitgliederverwaltung & Auswahl",
    )


@bp.route("/tags.html")
@admin_required
def tags_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Tags & Projekte",
        heading="Tag- und Projektverwaltung",
    )


@bp.route("/tickets.html")
@admin_required
def tickets_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Kartenverkauf",
        heading="Kartenverkauf & Saalpläne",
    )


@bp.route("/circulars.html")
@admin_required
def circulars_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Chorbriefe",
        heading="Chorbriefe verwalten & versenden",
    )


@bp.route("/links.html")
@admin_required
def links_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Links",
        heading="Persönliche Zugangslinks (Magic Links)",
    )


@bp.route("/photos.html")
@admin_required
def photos_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Fotos",
        heading="Fotoverwaltung & Who-is-Who",
    )


@bp.route("/member/changes.html")
@admin_required
def member_changes_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Datenänderungen",
        heading="Protokoll der Mitglieder-Datenänderungen",
    )
