from __future__ import annotations

from dataclasses import dataclass
import datetime
from email.message import EmailMessage
from email.utils import formatdate
import os
from pathlib import Path
import smtplib

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import case, delete, desc, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..auth import admin_required
from ..db import get_db, get_engine
from ..forms import (
    AdminPhotoScanForm,
    AdminRecordingScanForm,
    AdminTagDeleteForm,
    AdminTagForm,
    CleanupBankDataForm,
    GenerateRenewalsForm,
    MarkPaidForm,
    SendPrenotifyForm,
    SepaExportForm,
)
from ..helpers.photos import scan_tag_photos
from ..helpers.recordings import (
    is_safe_path_component,
    scan_tag_recording,
)
from ..helpers.sepa import (
    SepaCreditor,
    SepaDirectDebitTx,
    build_pain008_xml,
    default_collection_date,
)
from ..models import (
    Coupon,
    Instance,
    Member,
    Photo,
    Recording,
    RecordingFile,
    Sold,
    Subscription,
    Tag,
    Ticket,
    member_tag_table,
)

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


def _get_admin_instance_or_404(session: Session) -> Instance:
    inst = session.scalar(
        select(Instance).where(
            Instance.name == current_app.config["INSTANCE_NAME"]
        )
    )
    if inst is None:
        abort(404)
    return inst


def _get_admin_tag_or_404(session: Session, tag_id: int) -> Tag:
    tag = session.scalar(
        select(Tag)
        .join(Instance, Tag.instance_id == Instance.id)
        .where(
            Instance.name == current_app.config["INSTANCE_NAME"],
            Tag.id == tag_id,
        )
    )
    if tag is None:
        abort(404)
    return tag


def _list_directory_suggestions() -> tuple[list[str], list[str]]:
    photo_root = Path(current_app.config["PHOTO_PATH"])
    try:
        photopaths = [
            str((photo_root / d).resolve())
            for d in sorted(os.listdir(photo_root))
            if not d.startswith(".") and (photo_root / d).is_dir()
        ]
    except OSError:
        photopaths = []

    rec_root = Path(current_app.config["RECORDING_PATH"])
    rec_names: set[str] = set()
    for sub in ("flac", "mp3"):
        sub_dir = rec_root / sub
        try:
            for d in os.listdir(sub_dir):
                if not d.startswith(".") and (sub_dir / d).is_dir():
                    rec_names.add(d)
        except OSError:
            pass
    return photopaths, sorted(rec_names)


def _clean_optional(raw: str | None) -> str | None:
    cleaned = (raw or "").strip()
    return cleaned if cleaned else None


@bp.route("/tags.html")
@admin_required
def tags_list() -> str:
    session = get_db()
    tags = session.scalars(
        select(Tag)
        .join(Instance, Tag.instance_id == Instance.id)
        .where(Instance.name == current_app.config["INSTANCE_NAME"])
        .order_by(desc(Tag.id))
    ).all()

    member_counts = dict(
        session.execute(
            select(
                member_tag_table.c.tag_id,
                func.count(member_tag_table.c.member_id),
            ).group_by(member_tag_table.c.tag_id)
        ).all()
    )
    photo_counts = dict(
        session.execute(
            select(Photo.tag_id, func.count(Photo.id)).group_by(Photo.tag_id)
        ).all()
    )
    ticket_counts = dict(
        session.execute(
            select(Ticket.tag_id, func.count(Ticket.id))
            .where(or_(Ticket.sold_id.is_not(None), Ticket.wheelchair != "only"))
            .group_by(Ticket.tag_id)
        ).all()
    )
    rec_stats = {
        row.tag_id: (int(row.total or 0), int(row.bad or 0))
        for row in session.execute(
            select(
                RecordingFile.tag_id,
                func.count(RecordingFile.id).label("total"),
                func.sum(
                    case((RecordingFile.checksum_ok.is_(False), 1), else_=0)
                ).label("bad"),
            ).group_by(RecordingFile.tag_id)
        ).all()
    }

    rows = []
    pending_scan_count = 0
    bad_checksum_tags = 0
    total_recording_tags = 0
    for t in tags:
        has_rec = bool((t.recording or "").strip())
        rec_total, rec_bad = rec_stats.get(t.id, (0, 0))
        if has_rec:
            total_recording_tags += 1
            if rec_total == 0 or rec_bad > 0:
                pending_scan_count += 1
            if rec_bad > 0:
                bad_checksum_tags += 1
        rows.append(
            {
                "tag": t,
                "member_count": int(member_counts.get(t.id, 0)),
                "photo_count": int(photo_counts.get(t.id, 0)),
                "ticket_count": int(ticket_counts.get(t.id, 0)),
                "has_recording": has_rec,
                "rec_file_count": rec_total,
                "rec_bad_count": rec_bad,
            }
        )

    return render_template(
        "admin/tags.html",
        rows=rows,
        pending_scan_count=pending_scan_count,
        bad_checksum_tags=bad_checksum_tags,
        total_recording_tags=total_recording_tags,
    )


@bp.route("/tag/new.html", methods=["GET", "POST"])
@admin_required
def tag_new():
    session = get_db()
    inst = _get_admin_instance_or_404(session)
    photopaths, rec_suggestions = _list_directory_suggestions()

    if request.method == "GET":
        form = AdminTagForm(
            visible=True,
            rescan_recording=True,
            rescan_photos=True,
        )
    else:
        form = AdminTagForm()

    if form.validate_on_submit():
        desired_name = (form.name.data or "").strip()
        rec_slug = _clean_optional(form.recording.data)
        ok = True

        existing = session.scalar(select(Tag).where(Tag.name == desired_name))
        if existing is not None:
            form.name.errors.append("Ein Tag mit diesem Namen existiert bereits.")
            ok = False

        if rec_slug is not None and not is_safe_path_component(rec_slug):
            form.recording.errors.append(
                "Ungültiger Verzeichnisname für Aufnahme."
            )
            ok = False

        if ok:
            new_tag = Tag(
                name=desired_name,
                description=_clean_optional(form.description.data),
                visible=bool(form.visible.data),
                photopath=_clean_optional(form.photopath.data),
                photographer=_clean_optional(form.photographer.data),
                ticket_title=_clean_optional(form.ticket_title.data),
                ticket_description=_clean_optional(form.ticket_description.data),
                ticketmap_latexname=_clean_optional(
                    form.ticketmap_latexname.data
                ),
                recording=rec_slug,
                instance_id=inst.id,
                instance_order="",
            )
            inst.append_tag(new_tag)
            session.commit()

            if rec_slug:
                return redirect(
                    url_for("admin.tag_scan_page", tag_id=new_tag.id)
                )
            if new_tag.photopath:
                return redirect(
                    url_for("admin.tag_photo_scan_page", tag_id=new_tag.id)
                )
            flash(f"Tag „{new_tag.name}“ wurde angelegt.", "success")
            return redirect(url_for("admin.tags_list"))

    return render_template(
        "admin/tag_form.html",
        form=form,
        tag=None,
        is_new=True,
        rec_file_count=0,
        rec_bad_count=0,
        photo_count=0,
        photopaths=photopaths,
        rec_suggestions=rec_suggestions,
    )


@bp.route("/tag/<int:tag_id>/edit.html", methods=["GET", "POST"])
@admin_required
def tag_edit(tag_id: int):
    session = get_db()
    tag = _get_admin_tag_or_404(session, tag_id)
    photopaths, rec_suggestions = _list_directory_suggestions()

    stat_row = session.execute(
        select(
            func.count(RecordingFile.id).label("total"),
            func.sum(
                case((RecordingFile.checksum_ok.is_(False), 1), else_=0)
            ).label("bad"),
        ).where(RecordingFile.tag_id == tag.id)
    ).one()
    rec_file_count = int(stat_row.total or 0)
    rec_bad_count = int(stat_row.bad or 0)
    photo_count = int(
        session.scalar(
            select(func.count(Photo.id)).where(Photo.tag_id == tag.id)
        )
        or 0
    )

    if request.method == "GET":
        needs_auto_scan = bool(tag.recording) and (
            rec_file_count == 0 or rec_bad_count > 0
        )
        needs_photo_scan = bool(tag.photopath) and photo_count == 0
        form = AdminTagForm(
            name=tag.name,
            description=tag.description or "",
            visible=bool(tag.visible),
            photopath=tag.photopath or "",
            photographer=tag.photographer or "",
            ticket_title=tag.ticket_title or "",
            ticket_description=tag.ticket_description or "",
            ticketmap_latexname=tag.ticketmap_latexname or "",
            recording=tag.recording or "",
            rescan_recording=needs_auto_scan,
            rescan_photos=needs_photo_scan,
        )
    else:
        form = AdminTagForm()
        if tag.is_system_tag:
            form.name.data = tag.name

    if form.validate_on_submit():
        desired_name = tag.name if tag.is_system_tag else (form.name.data or "").strip()
        rec_slug = _clean_optional(form.recording.data)
        ok = True

        existing = session.scalar(
            select(Tag).where(Tag.name == desired_name, Tag.id != tag.id)
        )
        if existing is not None:
            form.name.errors.append("Ein anderer Tag verwendet diesen Namen bereits.")
            ok = False

        if rec_slug is not None and not is_safe_path_component(rec_slug):
            form.recording.errors.append(
                "Ungültiger Verzeichnisname für Aufnahme."
            )
            ok = False

        if ok:
            old_recording = tag.recording
            old_photopath = tag.photopath
            if not tag.is_system_tag:
                tag.name = desired_name
            tag.description = _clean_optional(form.description.data)
            tag.visible = bool(form.visible.data)
            tag.photopath = _clean_optional(form.photopath.data)
            tag.photographer = _clean_optional(form.photographer.data)
            tag.ticket_title = _clean_optional(form.ticket_title.data)
            tag.ticket_description = _clean_optional(
                form.ticket_description.data
            )
            tag.ticketmap_latexname = _clean_optional(
                form.ticketmap_latexname.data
            )
            tag.recording = rec_slug

            if not rec_slug and rec_file_count > 0:
                session.execute(
                    delete(RecordingFile).where(RecordingFile.tag_id == tag.id)
                )

            session.commit()

            should_scan = bool(rec_slug) and (
                bool(form.rescan_recording.data)
                or rec_slug != old_recording
                or rec_file_count == 0
                or rec_bad_count > 0
            )
            if should_scan:
                return redirect(url_for("admin.tag_scan_page", tag_id=tag.id))

            should_scan_photos = bool(tag.photopath) and (
                bool(form.rescan_photos.data)
                or tag.photopath != old_photopath
                or photo_count == 0
            )
            if should_scan_photos:
                return redirect(
                    url_for("admin.tag_photo_scan_page", tag_id=tag.id)
                )

            flash(f"Tag „{tag.name}“ wurde gespeichert.", "success")
            return redirect(url_for("admin.tags_list"))

    return render_template(
        "admin/tag_form.html",
        form=form,
        tag=tag,
        is_new=False,
        rec_file_count=rec_file_count,
        rec_bad_count=rec_bad_count,
        photo_count=photo_count,
        photopaths=photopaths,
        rec_suggestions=rec_suggestions,
    )


@bp.route("/tag/<int:tag_id>/delete.html", methods=["GET", "POST"])
@admin_required
def tag_delete(tag_id: int):
    session = get_db()
    tag = _get_admin_tag_or_404(session, tag_id)
    if tag.is_system_tag:
        flash(f"System-Tag „{tag.name}“ darf nicht gelöscht werden.", "danger")
        return redirect(url_for("admin.tags_list"))

    inst = _get_admin_instance_or_404(session)
    blockers: list[str] = []
    if inst.onsale_id == tag.id:
        blockers.append("Aktiver Kartenverkauf (onsale)")

    rec_purchases = (
        session.scalar(
            select(func.count(Recording.id)).where(Recording.tag_id == tag.id)
        )
        or 0
    )
    if rec_purchases:
        blockers.append(f"{rec_purchases} gekaufte Einzelaufnahme(n)")

    photo_cnt = (
        session.scalar(select(func.count(Photo.id)).where(Photo.tag_id == tag.id))
        or 0
    )
    if photo_cnt:
        blockers.append(f"{photo_cnt} Foto(s)")

    ticket_cnt = (
        session.scalar(
            select(func.count(Ticket.id)).where(Ticket.tag_id == tag.id)
        )
        or 0
    )
    sold_cnt = (
        session.scalar(select(func.count(Sold.id)).where(Sold.tag_id == tag.id))
        or 0
    )
    coupon_cnt = (
        session.scalar(
            select(func.count(Coupon.id)).where(Coupon.tag_id == tag.id)
        )
        or 0
    )
    if ticket_cnt or sold_cnt or coupon_cnt:
        blockers.append("Karten / Bestellungen / Gutscheine")

    member_cnt = (
        session.scalar(
            select(func.count(member_tag_table.c.member_id)).where(
                member_tag_table.c.tag_id == tag.id
            )
        )
        or 0
    )

    form = AdminTagDeleteForm()
    if form.validate_on_submit():
        if blockers:
            flash(
                "Tag kann nicht gelöscht werden, solange abhängige Daten existieren.",
                "danger",
            )
            return redirect(url_for("admin.tag_delete", tag_id=tag.id))
        deleted_name = tag.name
        session.delete(tag)
        session.commit()
        flash(f"Tag „{deleted_name}“ wurde gelöscht.", "success")
        return redirect(url_for("admin.tags_list"))

    return render_template(
        "admin/tag_delete.html",
        form=form,
        tag=tag,
        member_cnt=member_cnt,
        blockers=blockers,
    )


@bp.route("/tag/<int:tag_id>/scan.html")
@admin_required
def tag_scan_page(tag_id: int) -> str:
    session = get_db()
    tag = _get_admin_tag_or_404(session, tag_id)
    form = AdminRecordingScanForm()
    return render_template(
        "admin/tag_scan.html",
        form=form,
        heading=f"Aufnahme-Metadaten einlesen: {tag.name}",
        subtitle=tag.recording or "",
        post_url=url_for("admin.tag_scan_recording_stream", tag_id=tag.id),
    )


@bp.route("/tags/scan.html")
@admin_required
def tags_bulk_scan_page() -> str:
    scan_all = "1" if request.args.get("all") == "1" else "0"
    form = AdminRecordingScanForm(scan_all=scan_all)
    return render_template(
        "admin/tag_scan.html",
        form=form,
        heading=(
            "Alle Aufnahmen-Metadaten neu prüfen"
            if scan_all == "1"
            else "Fehlende & fehlerhafte Aufnahmen-Metadaten einlesen"
        ),
        subtitle="",
        post_url=url_for("admin.tags_bulk_scan_stream"),
    )


def _streaming_text_response(lines_iter) -> Response:
    return Response(
        lines_iter,
        mimetype="text/plain; charset=utf-8",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


@bp.route("/tag/<int:tag_id>/scan-recording.txt", methods=["POST"])
@admin_required
def tag_scan_recording_stream(tag_id: int) -> Response:
    form = AdminRecordingScanForm()
    if not form.validate_on_submit():
        abort(400)

    app_obj = current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(app_obj)
    factory = app_obj.extensions["sqlalchemy_session_factory"]
    recording_root = Path(app_obj.config["RECORDING_PATH"])
    instance_name = str(app_obj.config["INSTANCE_NAME"])

    def _generate():
        with factory() as stream_session:
            tag = stream_session.scalar(
                select(Tag)
                .join(Instance, Tag.instance_id == Instance.id)
                .where(Instance.name == instance_name, Tag.id == tag_id)
            )
            if tag is None:
                yield "Fehler: Tag nicht gefunden.\n"
                return
            slug = (tag.recording or "").strip()
            if not slug:
                yield f"[{tag.name}] Kein Aufnahme-Verzeichnis eingetragen.\n"
                return
            has_flac = (recording_root / "flac" / slug).is_dir()
            has_mp3 = (recording_root / "mp3" / slug).is_dir()
            if not has_flac and not has_mp3:
                yield (
                    f"[{tag.name}] Verzeichnis {slug!r} wurde unter "
                    f"{recording_root} (flac/ bzw. mp3/) nicht gefunden.\n"
                )
                return
            for line in scan_tag_recording(stream_session, tag, recording_root):
                yield line
            stream_session.commit()
            yield "Scan abgeschlossen.\n"

    return _streaming_text_response(_generate())


@bp.route("/tags/scan-recordings.txt", methods=["POST"])
@admin_required
def tags_bulk_scan_stream() -> Response:
    form = AdminRecordingScanForm()
    if not form.validate_on_submit():
        abort(400)

    scan_all = (form.scan_all.data or "") == "1"
    app_obj = current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(app_obj)
    factory = app_obj.extensions["sqlalchemy_session_factory"]
    recording_root = Path(app_obj.config["RECORDING_PATH"])
    instance_name = str(app_obj.config["INSTANCE_NAME"])

    def _generate():
        with factory() as stream_session:
            tags = stream_session.scalars(
                select(Tag)
                .join(Instance, Tag.instance_id == Instance.id)
                .where(
                    Instance.name == instance_name,
                    Tag.recording.is_not(None),
                    Tag.recording != "",
                )
                .order_by(Tag.id)
            ).all()

            rec_stats = {
                row.tag_id: (int(row.total or 0), int(row.bad or 0))
                for row in stream_session.execute(
                    select(
                        RecordingFile.tag_id,
                        func.count(RecordingFile.id).label("total"),
                        func.sum(
                            case(
                                (RecordingFile.checksum_ok.is_(False), 1),
                                else_=0,
                            )
                        ).label("bad"),
                    ).group_by(RecordingFile.tag_id)
                ).all()
            }

            targets = [
                t
                for t in tags
                if scan_all
                or rec_stats.get(t.id, (0, 0))[0] == 0
                or rec_stats.get(t.id, (0, 0))[1] > 0
            ]
            if not targets:
                yield "Alle Aufnahmen sind bereits vollständig eingelesen und geprüft.\n"
                return

            yield f"Starte Scan für {len(targets)} Tag(s) unter {recording_root} …\n\n"
            scanned_any = 0
            for t in targets:
                slug = (t.recording or "").strip()
                has_flac = (recording_root / "flac" / slug).is_dir()
                has_mp3 = (recording_root / "mp3" / slug).is_dir()
                if not has_flac and not has_mp3:
                    yield f"[{t.name}] Übersprungen ({slug} nicht auf dem Dateisystem vorhanden).\n"
                    continue
                for line in scan_tag_recording(stream_session, t, recording_root):
                    yield line
                stream_session.commit()
                scanned_any += 1
            yield f"\nGesamt-Scan abgeschlossen ({scanned_any} Aufnahme(n) aktualisiert).\n"

    return _streaming_text_response(_generate())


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


@bp.route("/tag/<int:tag_id>/scan-photos.html")
@admin_required
def tag_photo_scan_page(tag_id: int) -> str:
    session = get_db()
    tag = _get_admin_tag_or_404(session, tag_id)
    form = AdminPhotoScanForm()
    return render_template(
        "admin/tag_scan.html",
        form=form,
        heading=f"Fotos einlesen: {tag.name}",
        subtitle=tag.photopath or "",
        post_url=url_for("admin.tag_photo_scan_stream", tag_id=tag.id),
    )


@bp.route("/tag/<int:tag_id>/scan-photos.txt", methods=["POST"])
@admin_required
def tag_photo_scan_stream(tag_id: int) -> Response:
    form = AdminPhotoScanForm()
    if not form.validate_on_submit():
        abort(400)

    app_obj = current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(app_obj)
    factory = app_obj.extensions["sqlalchemy_session_factory"]
    thumb_root = Path(app_obj.config["THUMB_PATH"])
    mid_root = Path(app_obj.config["MID_PATH"])
    tile_root = Path(app_obj.config["TILE_PATH"])
    thumb_max = int(app_obj.config["THUMB_SIZE"])
    mid_max = int(app_obj.config["MID_SIZE"])
    tile_size = int(app_obj.config["TILE_SIZE"])
    instance_name = str(app_obj.config["INSTANCE_NAME"])

    def _generate():
        with factory() as stream_session:
            tag = stream_session.scalar(
                select(Tag)
                .join(Instance, Tag.instance_id == Instance.id)
                .where(Instance.name == instance_name, Tag.id == tag_id)
            )
            if tag is None:
                yield "Fehler: Tag nicht gefunden.\n"
                return
            for line in scan_tag_photos(
                stream_session,
                tag,
                thumb_root=thumb_root,
                mid_root=mid_root,
                tile_root=tile_root,
                thumb_max=thumb_max,
                mid_max=mid_max,
                tile_size=tile_size,
            ):
                yield line
            stream_session.commit()
            yield "Scan abgeschlossen.\n"

    return _streaming_text_response(_generate())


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
