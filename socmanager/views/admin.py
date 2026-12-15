from __future__ import annotations

from dataclasses import dataclass
import datetime
from email.message import EmailMessage
from email.utils import formatdate
import json
import os
from pathlib import Path
import smtplib

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import case, delete, desc, func, or_, select
from sqlalchemy.orm import Session, defer, selectinload

from ..auth import admin_required, get_current_member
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
from ..helpers.faces import (
    DEFAULT_DET_THRESHOLD,
    FaceEngine,
    boxes_overlap,
    clamp_det_threshold,
    full_photo_polygon,
    iter_scan_photo_faces,
    normalize_polygon_points,
    resolve_face_engine,
    save_resolved_draft_faces,
    scan_photo_faces,
)
from ..helpers.photos import (
    compute_max_zoom,
    has_tile_pyramid,
    scan_tag_photos,
)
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
from ..helpers.whoiswho import (
    load_tag_participants,
    match_instance_photos,
    refresh_avatars_for_members,
)
from ..models import (
    Coupon,
    Instance,
    Member,
    Photo,
    PhotoFace,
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


def _resolve_face_engine() -> FaceEngine:
    return resolve_face_engine()


def _split_admin_tag_description(tag: Tag) -> tuple[str, str]:
    raw = (tag.description or "").strip()
    if not raw:
        return (tag.name, "")
    if " (" in raw and raw.endswith(")"):
        head, tail = raw.rsplit(" (", 1)
        return (head.strip(), tail[:-1].strip())
    return (raw, "")


def _get_admin_tag_by_name_or_404(session: Session, tag_name: str) -> Tag:
    tag = session.scalar(
        select(Tag)
        .join(Instance, Tag.instance_id == Instance.id)
        .where(
            Instance.name == current_app.config["INSTANCE_NAME"],
            Tag.name == tag_name,
        )
    )
    if tag is None:
        abort(404)
    return tag


def _admin_photo_faces_load_option():
    return selectinload(Photo.faces).options(
        defer(PhotoFace.embedding),
        defer(PhotoFace.landmarks),
        selectinload(PhotoFace.member),
        selectinload(PhotoFace.confirmed_by),
    )


def _serialize_admin_faces(photo: Photo) -> list[dict]:
    ordered = sorted(photo.faces, key=lambda f: (f.left, f.top, f.id))
    return [
        {
            "id": f.id,
            "left": f.left,
            "top": f.top,
            "width": f.width,
            "height": f.height,
            "det_score": (
                round(float(f.det_score), 3) if f.det_score is not None else None
            ),
            "member_id": f.member_id,
            "member_name": (
                f"{f.member.firstname} {f.member.lastname}"
                if f.member is not None
                else None
            ),
            "confirmed_by_id": f.confirmed_by_id,
            "confirmed_by_name": (
                f"{f.confirmed_by.firstname} {f.confirmed_by.lastname}"
                if f.confirmed_by is not None
                else None
            ),
            "match_score": (
                round(float(f.match_score), 3)
                if f.match_score is not None
                else None
            ),
            "discarded": bool(f.discarded),
        }
        for f in ordered
    ]


@bp.route("/photos.html")
@admin_required
def photos_admin() -> str:
    session = get_db()
    engine_ok, engine_msg = _resolve_face_engine().status()

    photo_counts = dict(
        session.execute(
            select(Photo.tag_id, func.count(Photo.id))
            .join(Tag, Photo.tag_id == Tag.id)
            .join(Instance, Tag.instance_id == Instance.id)
            .where(Instance.name == current_app.config["INSTANCE_NAME"])
            .group_by(Photo.tag_id)
        ).all()
    )
    tag_ids = list(photo_counts.keys())
    tags = (
        session.scalars(
            select(Tag).where(Tag.id.in_(tag_ids)).order_by(desc(Tag.id))
        ).all()
        if tag_ids
        else []
    )

    face_stats = (
        {
            row.tag_id: (
                int(row.photo_cnt or 0),
                int(row.box_cnt or 0),
                int(row.matched_cnt or 0),
                int(row.confirmed_cnt or 0),
            )
            for row in session.execute(
                select(
                    Photo.tag_id,
                    func.count(func.distinct(PhotoFace.photo_id)).label("photo_cnt"),
                    func.sum(
                        case((PhotoFace.discarded.is_(False), 1), else_=0)
                    ).label("box_cnt"),
                    func.sum(
                        case(
                            (
                                (PhotoFace.discarded.is_(False))
                                & (PhotoFace.member_id.is_not(None)),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("matched_cnt"),
                    func.sum(
                        case(
                            (
                                (PhotoFace.discarded.is_(False))
                                & (PhotoFace.confirmed_by_id.is_not(None)),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("confirmed_cnt"),
                )
                .join(PhotoFace, PhotoFace.photo_id == Photo.id)
                .where(Photo.tag_id.in_(tag_ids))
                .group_by(Photo.tag_id)
            ).all()
        }
        if tag_ids
        else {}
    )

    rows = []
    total_photos = 0
    total_face_photos = 0
    total_boxes = 0
    total_matched = 0
    total_confirmed = 0
    for t in tags:
        p_cnt = int(photo_counts.get(t.id, 0))
        fp_cnt, b_cnt, m_cnt, c_cnt = face_stats.get(t.id, (0, 0, 0, 0))
        title, season = _split_admin_tag_description(t)
        total_photos += p_cnt
        total_face_photos += fp_cnt
        total_boxes += b_cnt
        total_matched += m_cnt
        total_confirmed += c_cnt
        rows.append(
            {
                "tag": t,
                "title": title,
                "season": season,
                "photo_count": p_cnt,
                "face_photo_count": fp_cnt,
                "box_count": b_cnt,
                "matched_count": m_cnt,
                "confirmed_count": c_cnt,
            }
        )

    return render_template(
        "admin/photos.html",
        rows=rows,
        total_photos=total_photos,
        total_face_photos=total_face_photos,
        total_boxes=total_boxes,
        total_matched=total_matched,
        total_confirmed=total_confirmed,
        engine_ok=engine_ok,
        engine_msg=engine_msg,
    )


@bp.route("/photos/match.html", methods=["POST"])
@admin_required
def photos_match_post() -> Response:
    session = get_db()
    inst = _get_admin_instance_or_404(session)
    tag_name = (request.form.get("tag_name") or "").strip() or None
    if tag_name is not None:
        _get_admin_tag_by_name_or_404(session, tag_name)
    stats = match_instance_photos(session, inst.id, tag_name=tag_name)
    session.commit()
    flash(
        f"Automatische Zuordnung abgeschlossen ({stats['photos']} Foto(s)): "
        f"{stats['auto_matched']} automatisch zugeordnet, "
        f"{stats['confirmed_kept']} bestätigte beibehalten.",
        "success",
    )
    if tag_name:
        return redirect(url_for("admin.photos_whoiswho_album", tag_name=tag_name))
    return redirect(url_for("admin.photos_admin"))


@bp.route("/photos/match.json", methods=["POST"])
@admin_required
def photos_match_json():
    payload = request.get_json(silent=True) or {}
    tag_name = str(payload.get("tag_name") or "").strip() or None
    photo_name = str(payload.get("photo_name") or "").strip() or None

    session = get_db()
    inst = _get_admin_instance_or_404(session)
    tag: Tag | None = None
    if tag_name:
        tag = _get_admin_tag_by_name_or_404(session, tag_name)

    stats = match_instance_photos(session, inst.id, tag_name=tag_name)
    session.commit()

    resp: dict = {"ok": True, "stats": stats}
    if tag is not None and photo_name:
        photo = session.scalar(
            select(Photo)
            .options(_admin_photo_faces_load_option())
            .where(Photo.tag_id == tag.id, Photo.name == photo_name)
        )
        if photo is not None:
            resp["faces"] = _serialize_admin_faces(photo)
    return jsonify(resp)


@bp.route("/photos/<tag_name>/")
@bp.route("/photos/<tag_name>/index.html")
@admin_required
def photos_whoiswho_album(tag_name: str):
    session = get_db()
    tag = _get_admin_tag_by_name_or_404(session, tag_name)
    work_title, season_label = _split_admin_tag_description(tag)
    engine_ok, engine_msg = _resolve_face_engine().status()
    default_thresh = clamp_det_threshold(
        current_app.config.get("FACE_DET_THRESHOLD", DEFAULT_DET_THRESHOLD)
    )
    photo_param = request.args.get("photo")

    if photo_param:
        photo_names = list(
            session.scalars(
                select(Photo.name)
                .where(Photo.tag_id == tag.id)
                .order_by(Photo.name)
            ).all()
        )
        try:
            target_idx = photo_names.index(photo_param)
        except ValueError:
            abort(404)

        photo = session.scalar(
            select(Photo)
            .options(_admin_photo_faces_load_option())
            .where(Photo.tag_id == tag.id, Photo.name == photo_param)
        )
        if photo is None:
            abort(404)

        is_json = request.args.get("json") == "1"
        skip_participants = (
            is_json and request.args.get("skip_participants") == "1"
        )
        participants = (
            None
            if skip_participants
            else load_tag_participants(
                session, tag.id, instance_id=tag.instance_id
            )
        )

        prev_name = photo_names[target_idx - 1] if target_idx > 0 else None
        next_name = (
            photo_names[target_idx + 1]
            if target_idx + 1 < len(photo_names)
            else None
        )

        tile_root = Path(current_app.config["TILE_PATH"])
        tile_size = int(current_app.config["TILE_SIZE"])
        tiles_ready = has_tile_pyramid(tile_root, photo.hash)
        max_zoom = compute_max_zoom(photo.width, photo.height, tile_size)
        tile_url_tpl = (
            url_for(
                "member.photo_tile",
                tag_name=tag.name,
                photo_hash=photo.hash,
                z=999991,
                x=999992,
                y=999993,
            )
            .replace("999991", "{z}")
            .replace("999992", "{x}")
            .replace("999993", "{y}")
        )
        viewer_payload = {
            "name": photo.name,
            "tagName": tag.name,
            "title": work_title,
            "season": season_label,
            "photographer": tag.photographer or "",
            "photoIndex": target_idx + 1,
            "totalPhotos": len(photo_names),
            "width": photo.width,
            "height": photo.height,
            "tileSize": tile_size,
            "maxZoom": max_zoom,
            "tilesReady": tiles_ready,
            "tileUrlTemplate": tile_url_tpl,
            "fallbackUrl": url_for(
                "member.photo_file", tag_name=tag.name, photo_name=photo.name
            ),
            "albumBackUrl": url_for(
                "admin.photos_whoiswho_album", tag_name=tag.name
            ),
            "selfUrl": url_for(
                "admin.photos_whoiswho_album",
                tag_name=tag.name,
                photo=photo.name,
            ),
            "prevPhoto": (
                {
                    "name": prev_name,
                    "url": url_for(
                        "admin.photos_whoiswho_album",
                        tag_name=tag.name,
                        photo=prev_name,
                    ),
                }
                if prev_name
                else None
            ),
            "nextPhoto": (
                {
                    "name": next_name,
                    "url": url_for(
                        "admin.photos_whoiswho_album",
                        tag_name=tag.name,
                        photo=next_name,
                    ),
                }
                if next_name
                else None
            ),
            "defaultThreshold": default_thresh,
            "engineOk": engine_ok,
            "faces": _serialize_admin_faces(photo),
            "urls": {
                "detectPhoto": url_for(
                    "admin.photo_detect_single_json", tag_name=tag.name
                ),
                "saveFaces": url_for(
                    "admin.photo_save_faces_json", tag_name=tag.name
                ),
                "createFace": url_for(
                    "admin.photo_create_face_json", tag_name=tag.name
                ),
                "clearFaces": url_for(
                    "admin.photo_clear_faces_json", tag_name=tag.name
                ),
                "matchPhotos": url_for("admin.photos_match_json"),
                "updateFaceTemplate": url_for(
                    "admin.photo_update_face_json",
                    tag_name=tag.name,
                    face_id=999999,
                ).replace("999999", "{id}"),
                "deleteFaceTemplate": url_for(
                    "admin.photo_delete_face_json",
                    tag_name=tag.name,
                    face_id=999999,
                ).replace("999999", "{id}"),
            },
        }
        if participants is not None:
            viewer_payload["participants"] = participants
        if is_json:
            return jsonify(viewer_payload)

        return render_template(
            "admin/photo_whoiswho.html",
            tag=tag,
            title=work_title,
            season=season_label,
            photo=photo,
            photo_index=target_idx + 1,
            total_photos=len(photo_names),
            prev_name=prev_name,
            next_name=next_name,
            default_thresh=default_thresh,
            engine_ok=engine_ok,
            engine_msg=engine_msg,
            viewer_payload=viewer_payload,
        )

    photos = session.scalars(
        select(Photo)
        .where(Photo.tag_id == tag.id)
        .order_by(Photo.name)
    ).all()
    if not photos:
        abort(404)

    photo_ids = [p.id for p in photos]
    stats_by_photo = {
        row.photo_id: (
            int(row.box_cnt or 0),
            int(row.matched_cnt or 0),
            int(row.confirmed_cnt or 0),
        )
        for row in session.execute(
            select(
                PhotoFace.photo_id,
                func.sum(
                    case((PhotoFace.discarded.is_(False), 1), else_=0)
                ).label("box_cnt"),
                func.sum(
                    case(
                        (
                            (PhotoFace.discarded.is_(False))
                            & (PhotoFace.member_id.is_not(None)),
                            1,
                        ),
                        else_=0,
                    )
                ).label("matched_cnt"),
                func.sum(
                    case(
                        (
                            (PhotoFace.discarded.is_(False))
                            & (PhotoFace.confirmed_by_id.is_not(None)),
                            1,
                        ),
                        else_=0,
                    )
                ).label("confirmed_cnt"),
            )
            .where(PhotoFace.photo_id.in_(photo_ids))
            .group_by(PhotoFace.photo_id)
        ).all()
    }

    items = []
    face_photo_count = 0
    total_box_count = 0
    total_matched_count = 0
    total_confirmed_count = 0
    for p in photos:
        b_cnt, m_cnt, c_cnt = stats_by_photo.get(p.id, (0, 0, 0))
        if b_cnt > 0:
            face_photo_count += 1
        total_box_count += b_cnt
        total_matched_count += m_cnt
        total_confirmed_count += c_cnt
        items.append(
            {
                "photo": p,
                "box_count": b_cnt,
                "matched_count": m_cnt,
                "confirmed_count": c_cnt,
            }
        )

    return render_template(
        "admin/photo_album.html",
        tag=tag,
        title=work_title,
        season=season_label,
        items=items,
        face_photo_count=face_photo_count,
        total_box_count=total_box_count,
        total_matched_count=total_matched_count,
        total_confirmed_count=total_confirmed_count,
        engine_ok=engine_ok,
        engine_msg=engine_msg,
    )


@bp.route("/photos/<tag_name>/detect-photo.json", methods=["POST"])
@admin_required
def photo_detect_single_json(tag_name: str):
    payload = request.get_json(silent=True) or {}
    photo_name = str(payload.get("photo_name") or "").strip()
    det_thresh = clamp_det_threshold(
        payload.get("threshold"),
        default=float(
            current_app.config.get("FACE_DET_THRESHOLD", DEFAULT_DET_THRESHOLD)
        ),
    )

    engine = _resolve_face_engine()
    ok, msg = engine.status()
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400

    session = get_db()
    tag = _get_admin_tag_by_name_or_404(session, tag_name)
    photo = session.scalar(
        select(Photo)
        .options(
            selectinload(Photo.tag),
            selectinload(Photo.faces),
        )
        .where(Photo.tag_id == tag.id, Photo.name == photo_name)
    )
    if photo is None:
        abort(404)

    raw_poly = payload.get("polygon")
    if raw_poly is None:
        polygon_pts = full_photo_polygon(photo)
    else:
        if not isinstance(raw_poly, list) or len(raw_poly) < 3:
            abort(400)
        try:
            polygon_pts = normalize_polygon_points(
                raw_poly, photo.width, photo.height
            )
        except (TypeError, ValueError):
            abort(400)
        if len(polygon_pts) < 3:
            abort(400)
        xs = [pt[0] for pt in polygon_pts]
        ys = [pt[1] for pt in polygon_pts]
        if (max(xs) - min(xs)) < 6 or (max(ys) - min(ys)) < 6:
            abort(400)

    poly_tuples = [(pt[0], pt[1]) for pt in polygon_pts]
    wants_stream = bool(payload.get("stream")) or (
        "application/x-ndjson" in (request.headers.get("Accept") or "")
    )
    if wants_stream:
        app_obj = current_app._get_current_object()  # type: ignore[attr-defined]
        get_engine(app_obj)
        factory = app_obj.extensions["sqlalchemy_session_factory"]
        tile_root = Path(app_obj.config["TILE_PATH"])
        tile_size = int(app_obj.config["TILE_SIZE"])
        target_photo_id = photo.id

        def _generate_ndjson():
            with factory() as stream_session:
                try:
                    s_photo = stream_session.scalar(
                        select(Photo)
                        .options(
                            selectinload(Photo.tag),
                            selectinload(Photo.faces),
                        )
                        .where(Photo.id == target_photo_id)
                    )
                    if s_photo is None:
                        yield (
                            json.dumps(
                                {"type": "result", "ok": False, "error": "Foto nicht gefunden."}
                            )
                            + "\n"
                        )
                        return

                    s_prev_mids = {
                        f.member_id
                        for f in s_photo.faces
                        if f.member_id is not None
                    }
                    final_stats: dict | None = None
                    for ev in iter_scan_photo_faces(
                        stream_session,
                        s_photo,
                        engine,
                        polygon=poly_tuples,
                        det_thresh=det_thresh,
                        tile_root=tile_root,
                        tile_size=tile_size,
                    ):
                        if ev.get("type") == "progress":
                            yield json.dumps(ev) + "\n"
                        elif ev.get("type") == "scan_done":
                            final_stats = ev["stats"]

                    assert final_stats is not None
                    if s_prev_mids:
                        refresh_avatars_for_members(stream_session, s_prev_mids)
                    stream_session.commit()

                    if not final_stats.get("saved", False):
                        draft_faces = final_stats.pop("draft_faces", [])
                        res_obj = {
                            "type": "result",
                            "ok": True,
                            "saved": False,
                            "stats": final_stats,
                            "faces": draft_faces,
                        }
                    else:
                        refreshed = stream_session.scalar(
                            select(Photo)
                            .options(_admin_photo_faces_load_option())
                            .where(Photo.id == target_photo_id)
                        )
                        assert refreshed is not None
                        res_obj = {
                            "type": "result",
                            "ok": True,
                            "saved": True,
                            "stats": final_stats,
                            "faces": _serialize_admin_faces(refreshed),
                        }
                    yield json.dumps(res_obj) + "\n"
                except Exception as exc:
                    stream_session.rollback()
                    yield (
                        json.dumps(
                            {"type": "result", "ok": False, "error": str(exc)}
                        )
                        + "\n"
                    )

        return Response(
            _generate_ndjson(),
            mimetype="application/x-ndjson",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-cache, no-store, must-revalidate",
            },
        )

    prev_mids = {f.member_id for f in photo.faces if f.member_id is not None}
    stats = scan_photo_faces(
        session,
        photo,
        engine,
        polygon=poly_tuples,
        det_thresh=det_thresh,
    )
    if prev_mids:
        refresh_avatars_for_members(session, prev_mids)
    session.commit()
    if not stats.get("saved", False):
        draft_faces = stats.pop("draft_faces", [])
        return jsonify(
            {
                "ok": True,
                "saved": False,
                "stats": stats,
                "faces": draft_faces,
            }
        )
    return jsonify(
        {
            "ok": True,
            "saved": True,
            "stats": stats,
            "faces": _serialize_admin_faces(photo),
        }
    )


@bp.route("/photos/<tag_name>/faces/save.json", methods=["POST"])
@admin_required
def photo_save_faces_json(tag_name: str):
    payload = request.get_json(silent=True) or {}
    photo_name = str(payload.get("photo_name") or "").strip()
    raw_faces = payload.get("faces")
    if not isinstance(raw_faces, list):
        abort(400)

    session = get_db()
    tag = _get_admin_tag_by_name_or_404(session, tag_name)
    photo = session.scalar(
        select(Photo)
        .options(
            selectinload(Photo.tag),
            selectinload(Photo.faces),
        )
        .where(Photo.tag_id == tag.id, Photo.name == photo_name)
    )
    if photo is None:
        abort(404)

    prev_mids = {f.member_id for f in photo.faces if f.member_id is not None}
    try:
        save_resolved_draft_faces(session, photo, raw_faces)
    except (KeyError, TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if prev_mids:
        refresh_avatars_for_members(session, prev_mids)
    session.commit()
    return jsonify(
        {
            "ok": True,
            "saved": True,
            "faces": _serialize_admin_faces(photo),
        }
    )


@bp.route("/photos/<tag_name>/faces.json", methods=["POST"])
@admin_required
def photo_create_face_json(tag_name: str):
    payload = request.get_json(silent=True) or {}
    photo_name = str(payload.get("photo_name") or "").strip()

    session = get_db()
    tag = _get_admin_tag_by_name_or_404(session, tag_name)
    photo = session.scalar(
        select(Photo)
        .options(
            selectinload(Photo.tag),
            _admin_photo_faces_load_option(),
        )
        .where(Photo.tag_id == tag.id, Photo.name == photo_name)
    )
    if photo is None:
        abort(404)

    try:
        raw_x = int(round(float(payload["left"])))
        raw_y = int(round(float(payload["top"])))
        raw_w = int(round(float(payload["width"])))
        raw_h = int(round(float(payload["height"])))
    except (KeyError, TypeError, ValueError):
        abort(400)

    x0 = max(0, min(photo.width - 4, raw_x))
    y0 = max(0, min(photo.height - 4, raw_y))
    w = max(4, min(photo.width - x0, raw_w))
    h = max(4, min(photo.height - y0, raw_h))

    new_box = (x0, y0, w, h)
    for existing_face in photo.faces:
        if boxes_overlap(
            new_box,
            (
                existing_face.left,
                existing_face.top,
                existing_face.width,
                existing_face.height,
            ),
        ):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": (
                            "Überlappende Gesichtsbereiche sind nicht erlaubt. "
                            "Der gezogene Rahmen überlappt mit einem bestehenden Bereich."
                        ),
                    }
                ),
                400,
            )

    face = PhotoFace(
        photo_id=photo.id,
        left=x0,
        top=y0,
        width=w,
        height=h,
        det_score=None,
    )

    session.add(face)
    photo.faces.append(face)
    session.commit()
    return jsonify(
        {
            "ok": True,
            "created_id": face.id,
            "faces": _serialize_admin_faces(photo),
        }
    )


@bp.route("/photos/<tag_name>/faces/clear.json", methods=["POST"])
@admin_required
def photo_clear_faces_json(tag_name: str):
    payload = request.get_json(silent=True) or {}
    photo_name = str(payload.get("photo_name") or "").strip()

    session = get_db()
    tag = _get_admin_tag_by_name_or_404(session, tag_name)
    photo = session.scalar(
        select(Photo).where(Photo.tag_id == tag.id, Photo.name == photo_name)
    )
    if photo is None:
        abort(404)

    prev_mids = set(
        session.scalars(
            select(PhotoFace.member_id).where(
                PhotoFace.photo_id == photo.id,
                PhotoFace.member_id.is_not(None),
            )
        ).all()
    )
    session.execute(delete(PhotoFace).where(PhotoFace.photo_id == photo.id))
    session.flush()
    if prev_mids:
        refresh_avatars_for_members(session, prev_mids)
    session.commit()
    return jsonify(
        {
            "ok": True,
            "faces": [],
        }
    )


@bp.route("/photos/<tag_name>/face/<int:face_id>/update.json", methods=["POST"])
@admin_required
def photo_update_face_json(tag_name: str, face_id: int):
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or "").strip()
    if action not in ("assign", "unassign", "discard", "undiscard"):
        abort(400)

    admin_member = get_current_member()
    assert admin_member is not None

    session = get_db()
    tag = _get_admin_tag_by_name_or_404(session, tag_name)
    face = session.scalar(
        select(PhotoFace)
        .join(Photo, PhotoFace.photo_id == Photo.id)
        .where(PhotoFace.id == face_id, Photo.tag_id == tag.id)
    )
    if face is None:
        abort(404)

    touched_mids: set[int] = set()
    if face.member_id is not None:
        touched_mids.add(face.member_id)

    if action == "assign":
        try:
            target_mid = int(payload["member_id"])
        except (KeyError, TypeError, ValueError):
            abort(400)

        in_tag = session.scalar(
            select(member_tag_table.c.member_id).where(
                member_tag_table.c.tag_id == tag.id,
                member_tag_table.c.member_id == target_mid,
            )
        )
        if in_tag is None:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Nur Teilnehmerinnen und Teilnehmer dieses Projekts dürfen zugeordnet werden.",
                    }
                ),
                400,
            )

        dup = session.scalar(
            select(PhotoFace.id).where(
                PhotoFace.photo_id == face.photo_id,
                PhotoFace.member_id == target_mid,
                PhotoFace.id != face.id,
            )
        )
        if dup is not None:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Diese Person ist auf diesem Foto bereits einem anderen Bereich zugeordnet.",
                    }
                ),
                400,
            )

        face.discarded = False
        face.member_id = target_mid
        face.confirmed_by_id = admin_member.id
        face.match_score = 1.0
        touched_mids.add(target_mid)
    elif action == "unassign":
        face.member_id = None
        face.confirmed_by_id = None
        face.match_score = None
    elif action == "discard":
        face.discarded = True
        face.member_id = None
        face.confirmed_by_id = None
        face.match_score = None
    elif action == "undiscard":
        face.discarded = False

    session.flush()
    if touched_mids:
        refresh_avatars_for_members(session, touched_mids)
    session.commit()

    photo = session.scalar(
        select(Photo)
        .options(_admin_photo_faces_load_option())
        .where(Photo.id == face.photo_id)
    )
    assert photo is not None
    return jsonify({"ok": True, "faces": _serialize_admin_faces(photo)})


@bp.route("/photos/<tag_name>/face/<int:face_id>/delete.json", methods=["POST"])
@admin_required
def photo_delete_face_json(tag_name: str, face_id: int):
    session = get_db()
    tag = _get_admin_tag_by_name_or_404(session, tag_name)
    face = session.scalar(
        select(PhotoFace)
        .join(Photo, PhotoFace.photo_id == Photo.id)
        .where(PhotoFace.id == face_id, Photo.tag_id == tag.id)
    )
    if face is None:
        abort(404)

    photo_id = face.photo_id
    old_mid = face.member_id
    session.delete(face)
    session.flush()
    if old_mid is not None:
        refresh_avatars_for_members(session, [old_mid])
    session.commit()

    photo = session.scalar(
        select(Photo)
        .options(_admin_photo_faces_load_option())
        .where(Photo.id == photo_id)
    )
    assert photo is not None
    return jsonify({"ok": True, "faces": _serialize_admin_faces(photo)})


@bp.route("/member/changes.html")
@admin_required
def member_changes_placeholder() -> str:
    return render_template(
        "admin/placeholder.html",
        page_title="Datenänderungen",
        heading="Protokoll der Mitglieder-Datenänderungen",
    )
