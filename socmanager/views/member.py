from __future__ import annotations

import datetime
from email.message import EmailMessage
from email.utils import formatdate
import io
from pathlib import Path
import re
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
    send_file,
    url_for,
)
from markupsafe import escape
from sqlalchemy import case, delete, desc, func, or_, select
from sqlalchemy.orm import defer, selectinload

from ..auth import get_current_member, login_required
from ..db import get_db
from ..forms import (
    MemberAccessForm,
    MemberDataForm,
    SingleRecordingOrderForm,
    SubscriptionBankUpdateForm,
    SubscriptionCancelForm,
    SubscriptionOrderForm,
    make_select_choice,
    parse_coord_decimal,
)
from ..helpers import passwd as passwd_helper
from ..helpers.photos import (
    compute_max_zoom,
    has_tile_pyramid,
    scale_legacy_label_to_full_pixels,
)
from ..helpers.recordings import (
    AUDIO_MIMETYPES,
    format_duration,
    format_exact_bytes,
    format_filesize,
    is_safe_path_component,
    iter_track_bytes,
    iter_zip_bytes,
    list_format_files,
    make_checksum_mismatch_handler,
    stream_with_sha256_check,
    update_webdav_password,
)
from ..helpers.sepa import mask_iban_x
from ..helpers.whoiswho import (
    PLACEHOLDER_AVATAR_SVG,
    VOICE_NAMES,
    acquire_or_refresh_photo_lock,
    encode_custom_upload_avatar_jpeg,
    is_whoiswho_enabled,
    load_opted_out_member_ids,
    load_tag_participants,
    refresh_avatars_for_members,
    refresh_member_avatar,
    release_photo_lock,
    render_face_crop_jpeg,
)
from ..models import (
    Attachment,
    Change,
    Circular,
    Instance,
    Member,
    MemberWhoiswho,
    Message,
    Photo,
    PhotoEditLock,
    PhotoFace,
    PhotoFaceExclusion,
    PhotoLabel,
    Recording,
    RecordingFile,
    Subscription,
    Tag,
    member_tag_table,
)
from ..password import hash_password_for_storage, verify_password

bp = Blueprint("member", __name__, url_prefix="/member")

CIRCULARS_PER_PAGE = 20
PHOTOS_PER_PAGE = 20

ATTACHMENT_TYPE_INFO: dict[str, tuple[str, str]] = {
    "application/pdf": ("PDF-Dokument", "pdf"),
    "text/calendar": ("iCalendar-Termin", "calendar"),
    "application/vnd.google-earth.kml+xml": ("Google-Earth-KML", "map"),
    "image/jpeg": ("JPEG-Bild", "image"),
    "image/png": ("PNG-Bild", "image"),
}


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}".replace(".", ",") + " kB"
    return f"{size / (1024 * 1024):.1f}".replace(".", ",") + " MB"


def _render_circular_html(raw_html: str, member: Member) -> str:
    placeholders = {
        "firstname": str(escape(member.firstname)),
        "lastname": str(escape(member.lastname)),
        "salutation": str(escape(member.salutation)),
    }
    try:
        return raw_html % placeholders
    except (KeyError, ValueError, TypeError):
        return re.sub(
            r"%\((firstname|lastname|salutation)\)s",
            lambda m: placeholders[m.group(1)],
            raw_html,
        )


def _pagination_window(page: int, total_pages: int) -> list[int | None]:
    if total_pages <= 7:
        return list(range(1, total_pages + 1))
    pages: set[int] = {1, total_pages, page}
    for delta in (-2, -1, 1, 2):
        candidate = page + delta
        if 1 <= candidate <= total_pages:
            pages.add(candidate)
    ordered = sorted(pages)
    result: list[int | None] = []
    prev = 0
    for p in ordered:
        if prev and p - prev > 1:
            if p - prev == 2:
                result.append(prev + 1)
            else:
                result.append(None)
        result.append(p)
        prev = p
    return result


def _get_and_mark_member_message(
    session, member_id: int, circular_ref: str
) -> Message:
    if circular_ref.isdigit():
        cond = or_(Circular.id == int(circular_ref), Circular.name == circular_ref)
    else:
        cond = Circular.name == circular_ref

    msg = session.scalar(
        select(Message)
        .join(Circular)
        .options(selectinload(Message.circular))
        .where(Message.member_id == member_id, cond)
    )
    if msg is None:
        abort(404)
    if msg.access_by is None:
        msg.access_by = "online"
        msg.access_when = datetime.datetime.now()
        session.commit()
    return msg


def _clean_text(new_raw: str | None, old_val: str | None) -> str | None:
    cleaned = (new_raw or "").strip()
    if not cleaned:
        return "" if old_val == "" else None
    return cleaned


@bp.route("/")
@bp.route("/index.html")
@login_required
def index() -> Response:
    return redirect(url_for("member.data"))


@bp.route("/data.html")
@login_required
def data() -> str:
    member = get_current_member()
    assert member is not None
    visible_tags = [t for t in member.tags if t.visible]
    has_password = bool(member.passwd)
    return render_template(
        "member/data.html",
        visible_tags=visible_tags,
        has_password=has_password,
    )


@bp.route("/data_edit.html", methods=["GET", "POST"])
@login_required
def data_edit():
    member = get_current_member()
    assert member is not None

    if request.method == "GET":
        form = MemberDataForm(
            title=member.title or "",
            co=member.co or "",
            street=member.street or "",
            zip=member.zip or "",
            city=member.city or "",
            lateral=f"{member.lateral:.6f}" if member.lateral is not None else "",
            longitudinal=(
                f"{member.longitudinal:.6f}"
                if member.longitudinal is not None
                else ""
            ),
            phone=member.phone or "",
            email=member.email or "",
            email_private=bool(member.email_private),
            birthday=member.birthday,
            birthday_private=bool(member.birthday_private),
            note=member.note or "",
        )
    else:
        form = MemberDataForm()

    if form.validate_on_submit():
        session = get_db()
        old_snapshot = member.audit_snapshot()

        member.title = _clean_text(form.title.data, member.title)
        member.co = _clean_text(form.co.data, member.co)
        member.street = _clean_text(form.street.data, member.street)
        member.zip = _clean_text(form.zip.data, member.zip)
        member.city = _clean_text(form.city.data, member.city)
        member.lateral = parse_coord_decimal(
            form.lateral.data, min_val=-90, max_val=90, label="Breitengrad"
        )
        member.longitudinal = parse_coord_decimal(
            form.longitudinal.data, min_val=-180, max_val=180, label="Längengrad"
        )
        member.phone = _clean_text(form.phone.data, member.phone)
        member.email = _clean_text(form.email.data, member.email)
        member.email_private = bool(form.email_private.data)
        member.birthday = form.birthday.data
        member.birthday_private = bool(form.birthday_private.data)
        member.note = _clean_text(form.note.data, member.note)

        new_snapshot = member.audit_snapshot()
        if old_snapshot != new_snapshot:
            session.add(
                Change(
                    text=f"{old_snapshot}\n\nwurde geändert in\n\n{new_snapshot}",
                    note="Änderung von Mitgliederdaten",
                    member_id=member.id,
                    editor_id=member.id,
                )
            )
            session.commit()
            flash("Deine Mitgliederdaten wurden gespeichert.", "success")
        else:
            flash("Keine Änderungen an Deinen Mitgliederdaten vorgenommen.", "info")
        return redirect(url_for("member.data"))

    return render_template("member/data_edit.html", form=form)


@bp.route("/access.html", methods=["GET", "POST"])
@login_required
def access():
    member = get_current_member()
    assert member is not None
    has_password = bool(member.passwd)

    if request.method == "GET":
        form = MemberAccessForm(login=member.login or "")
    else:
        form = MemberAccessForm()

    if form.validate_on_submit():
        session = get_db()
        desired_login = (form.login.data or "").strip()
        old_pw = form.old_passwd.data or ""
        new_pw = form.new_passwd.data or ""

        ok = True
        if not desired_login:
            form.login.errors.append("Bitte einen Benutzernamen angeben.")
            ok = False
        else:
            existing = session.scalar(
                select(Member).where(
                    Member.login == desired_login, Member.id != member.id
                )
            )
            if existing is not None:
                form.login.errors.append(
                    "Dieser Benutzername wird bereits von einem anderen Chormitglied verwendet."
                )
                ok = False

        if has_password:
            if not old_pw:
                form.old_passwd.errors.append(
                    "Bitte Dein bisheriges Passwort zur Bestätigung eingeben."
                )
                ok = False
            else:
                valid_old, _ = verify_password(old_pw, member.salt, member.passwd)
                if not valid_old:
                    form.old_passwd.errors.append(
                        "Das bisherige Passwort stimmt nicht."
                    )
                    ok = False
        else:
            if old_pw:
                form.old_passwd.errors.append(
                    "Es ist bisher noch kein Passwort hinterlegt – bitte dieses Feld leer lassen."
                )
                ok = False

        if ok:
            old_snapshot = member.audit_snapshot()
            use_scrypt = bool(
                current_app.config.get("UPGRADE_LEGACY_PASSWORDS", False)
            )
            member.login = desired_login
            member.salt, member.passwd = hash_password_for_storage(
                new_pw, use_scrypt=use_scrypt
            )
            new_snapshot = member.audit_snapshot()
            if old_snapshot != new_snapshot:
                session.add(
                    Change(
                        text=f"{old_snapshot}\n\nwurde geändert in\n\n{new_snapshot}",
                        note="Änderung von Zugangsdaten",
                        member_id=member.id,
                        editor_id=member.id,
                    )
                )
            session.commit()
            flash("Deine Zugangsdaten (Benutzername & Passwort) wurden gespeichert.", "success")
            return redirect(url_for("member.data"))

    return render_template(
        "member/access.html",
        form=form,
        has_password=has_password,
    )


@bp.route("/circulars.html")
@login_required
def circulars() -> str:
    member = get_current_member()
    assert member is not None
    session = get_db()

    total_count = (
        session.scalar(
            select(func.count(Message.id)).where(Message.member_id == member.id)
        )
        or 0
    )
    total_pages = max(
        1, (total_count + CIRCULARS_PER_PAGE - 1) // CIRCULARS_PER_PAGE
    )
    raw_page = request.args.get("page", 1, type=int)
    page = 1 if raw_page is None or raw_page < 1 else min(raw_page, total_pages)

    messages = session.scalars(
        select(Message)
        .join(Circular)
        .options(selectinload(Message.circular))
        .where(Message.member_id == member.id)
        .order_by(desc(Circular.created), desc(Circular.id))
        .limit(CIRCULARS_PER_PAGE)
        .offset((page - 1) * CIRCULARS_PER_PAGE)
    ).all()

    circ_ids = [m.circular_id for m in messages]
    att_counts: dict[int, int] = {}
    if circ_ids:
        att_counts = dict(
            session.execute(
                select(Attachment.circular_id, func.count(Attachment.id))
                .where(Attachment.circular_id.in_(circ_ids))
                .group_by(Attachment.circular_id)
            ).all()
        )

    items = [
        {
            "circular": m.circular,
            "is_read": m.access_by is not None,
            "attachment_count": att_counts.get(m.circular_id, 0),
        }
        for m in messages
    ]

    start_idx = (page - 1) * CIRCULARS_PER_PAGE + 1 if total_count else 0
    end_idx = min(page * CIRCULARS_PER_PAGE, total_count)

    return render_template(
        "member/circulars.html",
        items=items,
        page=page,
        total_pages=total_pages,
        total_count=total_count,
        start_idx=start_idx,
        end_idx=end_idx,
        page_window=_pagination_window(page, total_pages),
    )


@bp.route("/privacy.html")
@login_required
def privacy() -> str:
    return render_template("member/privacy.html")


@bp.route("/tags.html")
@login_required
def tags() -> str:
    member = get_current_member()
    assert member is not None
    visible_tags = [t for t in member.tags if t.visible]
    return render_template("member/tags.html", visible_tags=visible_tags)


@bp.route("/message/<name>/show.html", methods=["GET", "POST"])
@login_required
def message_show(name: str) -> str:
    member = get_current_member()
    assert member is not None
    session = get_db()
    msg = _get_and_mark_member_message(session, member.id, name)

    rendered_html = _render_circular_html(msg.circular.html, member)
    has_h1 = "<h1" in rendered_html.lower()

    att_rows = session.execute(
        select(
            Attachment.name,
            Attachment.mimetype,
            func.octet_length(Attachment.data).label("size"),
        )
        .where(Attachment.circular_id == msg.circular_id)
        .order_by(Attachment.circular_order, Attachment.id)
    ).all()

    attachments = []
    for att_name, att_mime, att_size in att_rows:
        type_label, icon_kind = ATTACHMENT_TYPE_INFO.get(
            att_mime, (att_mime, "file")
        )
        attachments.append(
            {
                "name": att_name,
                "mimetype": att_mime,
                "type_label": type_label,
                "icon_kind": icon_kind,
                "size_label": _format_bytes(int(att_size or 0)),
            }
        )

    # Determine neighbor circulars (newer / older) and exact archive page for this member
    ordered_nav = session.execute(
        select(
            Circular.id,
            Circular.name,
            Circular.title,
            Circular.created,
        )
        .join(Message, Message.circular_id == Circular.id)
        .where(Message.member_id == member.id)
        .order_by(desc(Circular.created), desc(Circular.id))
    ).all()

    newer_circular = None
    older_circular = None
    return_page: int | None = None
    for idx, nav_row in enumerate(ordered_nav):
        if nav_row.id == msg.circular_id:
            if idx > 0:
                newer_circular = ordered_nav[idx - 1]
            if idx + 1 < len(ordered_nav):
                older_circular = ordered_nav[idx + 1]
            page_for_item = (idx // CIRCULARS_PER_PAGE) + 1
            return_page = page_for_item if page_for_item > 1 else None
            break

    return render_template(
        "member/message.html",
        circular=msg.circular,
        rendered_html=rendered_html,
        has_h1=has_h1,
        attachments=attachments,
        newer_circular=newer_circular,
        older_circular=older_circular,
        return_page=return_page,
    )


@bp.route("/message/<name>/<path:filename>")
@login_required
def message_attachment(name: str, filename: str) -> Response:
    member = get_current_member()
    assert member is not None
    session = get_db()
    msg = _get_and_mark_member_message(session, member.id, name)

    att = session.scalar(
        select(Attachment).where(
            Attachment.circular_id == msg.circular_id,
            Attachment.name == filename,
        )
    )
    if att is None:
        abort(404)

    return send_file(
        io.BytesIO(att.data),
        mimetype=att.mimetype,
        as_attachment=True,
        download_name=att.name,
    )


def _split_tag_description(tag: Tag) -> tuple[str, str]:
    raw = (tag.description or tag.name).strip()
    if " (" in raw and raw.endswith(")"):
        title, rest = raw.rsplit(" (", 1)
        return title.strip(), rest[:-1].strip()
    return raw, ""


def _get_recording_tag_or_404(session, slug: str) -> Tag:
    if not is_safe_path_component(slug):
        abort(404)
    tag = session.scalar(
        select(Tag)
        .join(Instance, Tag.instance_id == Instance.id)
        .where(
            Instance.name == current_app.config["INSTANCE_NAME"],
            Tag.recording == slug,
        )
    )
    if tag is None:
        abort(404)
    return tag


def _member_can_access_recording(session, member: Member, tag_id: int) -> bool:
    if member.subscription_active:
        return True
    owned_id = session.scalar(
        select(Recording.id).where(
            Recording.member_id == member.id,
            Recording.tag_id == tag_id,
        )
    )
    return owned_id is not None


def _build_recording_catalog(session, tags: list[Tag]) -> list[dict]:
    if not tags:
        return []
    tag_ids = [t.id for t in tags]
    all_files = session.scalars(
        select(RecordingFile)
        .where(RecordingFile.tag_id.in_(tag_ids))
        .order_by(RecordingFile.filename)
    ).all()
    files_by_tag: dict[int, list[RecordingFile]] = {}
    for rf in all_files:
        files_by_tag.setdefault(rf.tag_id, []).append(rf)

    catalog: list[dict] = []
    for t in tags:
        slug = (t.recording or "").strip()
        work_title, season_label = _split_tag_description(t)
        rfs = files_by_tag.get(t.id, [])
        by_name = {rf.filename: rf for rf in rfs}

        formats_info = []
        canonical_duration: int | None = None
        latest_ts: datetime.datetime | None = None
        canonical_track_count: int | None = None

        for rf in rfs:
            if latest_ts is None or rf.timestamp > latest_ts:
                latest_ts = rf.timestamp

        for fmt, badge_label in (("mp3", "MP3"), ("flac", "FLAC"), ("wav", "WAV")):
            ext = f".{fmt}"
            tracks = [rf for rf in rfs if rf.filename.endswith(ext)]
            zip_name = f"{slug}_{fmt}.zip"
            zip_rf = by_name.get(zip_name)
            fmt_duration = (
                zip_rf.duration
                if zip_rf is not None
                else (sum(tr.duration for tr in tracks) if tracks else None)
            )
            if canonical_duration is None and fmt_duration is not None:
                canonical_duration = fmt_duration
            if canonical_track_count is None and tracks:
                canonical_track_count = len(tracks)

            formats_info.append(
                {
                    "fmt": fmt,
                    "label": badge_label,
                    "track_count": len(tracks) if tracks else None,
                    "zip_name": zip_name,
                    "zip_size_label": (
                        format_filesize(zip_rf.size) if zip_rf is not None else None
                    ),
                    "zip_size_bytes_label": (
                        format_exact_bytes(zip_rf.size)
                        if zip_rf is not None
                        else None
                    ),
                    "zip_sha256": zip_rf.sha256 if zip_rf is not None else None,
                    "zip_duration_label": (
                        format_duration(fmt_duration)
                        if fmt_duration is not None
                        else None
                    ),
                }
            )

        catalog.append(
            {
                "tag": t,
                "slug": slug,
                "title": work_title,
                "season": season_label,
                "has_metadata": bool(rfs),
                "track_count": canonical_track_count,
                "duration_label": (
                    format_duration(canonical_duration)
                    if canonical_duration is not None
                    else None
                ),
                "recorded_at": latest_ts,
                "formats": formats_info,
            }
        )
    return catalog


def _build_archive_stats(session, tags: list[Tag]) -> dict | None:
    """Compute archive-wide track duration (single format, excluding ZIPs) and MP3/FLAC/WAV byte sums."""
    if not tags:
        return None
    tag_ids = [t.id for t in tags]
    rows = session.execute(
        select(
            RecordingFile.tag_id,
            RecordingFile.filename,
            RecordingFile.duration,
            RecordingFile.size,
        ).where(RecordingFile.tag_id.in_(tag_ids))
    ).all()

    size_by_fmt: dict[str, int] = {"mp3": 0, "flac": 0, "wav": 0}
    tracks_by_tag_fmt: dict[int, dict[str, list[int]]] = {}

    for tag_id, filename, duration, size in rows:
        if filename.endswith(".zip"):
            continue
        dot = filename.rfind(".")
        if dot < 0:
            continue
        ext = filename[dot + 1 :].lower()
        if ext not in size_by_fmt:
            continue
        size_by_fmt[ext] += int(size)
        tracks_by_tag_fmt.setdefault(tag_id, {}).setdefault(ext, []).append(
            int(duration)
        )

    if not tracks_by_tag_fmt:
        return None

    total_duration = 0
    total_tracks = 0
    for fmt_map in tracks_by_tag_fmt.values():
        chosen = (
            fmt_map.get("flac")
            or fmt_map.get("wav")
            or fmt_map.get("mp3")
            or []
        )
        total_duration += sum(chosen)
        total_tracks += len(chosen)

    return {
        "recording_count": len(tracks_by_tag_fmt),
        "track_count": total_tracks,
        "total_duration": total_duration,
        "duration_label": format_duration(total_duration),
        "formats": [
            {
                "fmt": fmt,
                "label": label,
                "size": size_by_fmt[fmt],
                "size_label": format_filesize(size_by_fmt[fmt]),
                "size_bytes_label": format_exact_bytes(size_by_fmt[fmt]),
            }
            for fmt, label in (("mp3", "MP3"), ("flac", "FLAC"), ("wav", "WAV"))
        ],
    }


@bp.route("/recordings.html")
@login_required
def recordings() -> str:
    member = get_current_member()
    assert member is not None
    session = get_db()

    all_recording_tags = list(
        session.scalars(
            select(Tag)
            .join(Instance, Tag.instance_id == Instance.id)
            .where(
                Instance.name == current_app.config["INSTANCE_NAME"],
                Tag.recording.is_not(None),
                Tag.recording != "",
            )
            .order_by(desc(Tag.id))
        ).all()
    )

    owned_tag_ids = set(
        session.scalars(
            select(Recording.tag_id).where(Recording.member_id == member.id)
        ).all()
    )

    if member.subscription_active:
        visible_tags = all_recording_tags
        buyable_count = 0
        is_paying_subscriber = bool(
            (member.subscription_iban or "").strip()
            or session.scalar(
                select(Subscription.id)
                .where(Subscription.member_id == member.id)
                .limit(1)
            )
        )
    else:
        visible_tags = [t for t in all_recording_tags if t.id in owned_tag_ids]
        buyable_count = sum(
            1 for t in all_recording_tags if t.id not in owned_tag_ids
        )
        is_paying_subscriber = False

    catalog = _build_recording_catalog(session, visible_tags)
    archive_stats = _build_archive_stats(session, all_recording_tags)
    return render_template(
        "member/recordings.html",
        catalog=catalog,
        archive_stats=archive_stats,
        buyable_count=buyable_count,
        is_paying_subscriber=is_paying_subscriber,
        recording_price=current_app.config["RECORDING_PRICE"],
        subscription_initial=current_app.config["SUBSCRIPTION_INITIAL"],
        subscription_annual=current_app.config["SUBSCRIPTION_ANNUAL"],
    )


@bp.route("/recording/<slug>/index-<fmt>.html")
@login_required
def recording_track_list(slug: str, fmt: str) -> str:
    if fmt not in ("mp3", "flac", "wav"):
        abort(404)
    member = get_current_member()
    assert member is not None
    session = get_db()
    tag = _get_recording_tag_or_404(session, slug)
    if not _member_can_access_recording(session, member, tag.id):
        abort(403)

    recording_root = Path(current_app.config["RECORDING_PATH"])
    disk_files = list_format_files(recording_root, slug, fmt)

    meta_rows = session.scalars(
        select(RecordingFile)
        .where(RecordingFile.tag_id == tag.id)
        .order_by(RecordingFile.filename)
    ).all()
    meta_by_name = {rf.filename: rf for rf in meta_rows}

    ext = f".{fmt}"
    filenames = (
        disk_files
        if disk_files
        else [rf.filename for rf in meta_rows if rf.filename.endswith(ext)]
    )

    tracks = []
    duration_sum = 0
    have_all_durations = bool(filenames)
    for fname in filenames:
        rf = meta_by_name.get(fname)
        if rf is not None:
            duration_sum += rf.duration
        else:
            have_all_durations = False
        tracks.append(
            {
                "filename": fname,
                "timestamp": rf.timestamp if rf is not None else None,
                "duration_label": (
                    format_duration(rf.duration) if rf is not None else None
                ),
                "size_label": (
                    format_filesize(rf.size) if rf is not None else None
                ),
                "size_bytes_label": (
                    format_exact_bytes(rf.size) if rf is not None else None
                ),
                "sha256": rf.sha256 if rf is not None else None,
            }
        )

    zip_name = f"{slug}_{fmt}.zip"
    zip_rf = meta_by_name.get(zip_name)
    total_dur = (
        zip_rf.duration
        if zip_rf is not None
        else (duration_sum if have_all_durations else None)
    )
    work_title, season_label = _split_tag_description(tag)

    return render_template(
        "member/recording.html",
        tag=tag,
        slug=slug,
        fmt=fmt,
        fmt_upper=fmt.upper(),
        title=work_title,
        season=season_label,
        tracks=tracks,
        total_duration_label=(
            format_duration(total_dur) if total_dur is not None else None
        ),
        zip_name=zip_name,
        zip_size_label=(
            format_filesize(zip_rf.size) if zip_rf is not None else None
        ),
        zip_size_bytes_label=(
            format_exact_bytes(zip_rf.size) if zip_rf is not None else None
        ),
        zip_sha256=zip_rf.sha256 if zip_rf is not None else None,
    )


@bp.route("/recording/<archive_name>.zip")
@login_required
def recording_zip_download(archive_name: str) -> Response:
    slug, sep, fmt = archive_name.rpartition("_")
    if not sep or fmt not in ("mp3", "flac", "wav"):
        abort(404)
    member = get_current_member()
    assert member is not None
    session = get_db()
    tag = _get_recording_tag_or_404(session, slug)
    if not _member_can_access_recording(session, member, tag.id):
        abort(403)

    recording_root = Path(current_app.config["RECORDING_PATH"])
    if not list_format_files(recording_root, slug, fmt):
        abort(404)

    zip_filename = f"{slug}_{fmt}.zip"
    meta = session.scalar(
        select(RecordingFile).where(
            RecordingFile.tag_id == tag.id,
            RecordingFile.filename == zip_filename,
        )
    )

    mismatch_cb = make_checksum_mismatch_handler()
    stream = stream_with_sha256_check(
        iter_zip_bytes(recording_root, slug, fmt),
        recording_file_id=meta.id if meta is not None else None,
        expected_sha256=meta.sha256 if meta is not None else None,
        expected_size=meta.size if meta is not None else None,
        on_mismatch=mismatch_cb,
    )
    headers = {
        "Content-Disposition": f'attachment; filename="{zip_filename}"',
    }
    if meta is not None and meta.checksum_ok:
        headers["Content-Length"] = str(meta.size)

    return Response(
        stream,
        mimetype="application/zip",
        headers=headers,
        direct_passthrough=True,
    )


@bp.route("/recording/<slug>/<filename>")
@login_required
def recording_track_download(slug: str, filename: str) -> Response:
    if not is_safe_path_component(filename) or "." not in filename:
        abort(404)
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext not in ("mp3", "flac", "wav"):
        abort(404)

    member = get_current_member()
    assert member is not None
    session = get_db()
    tag = _get_recording_tag_or_404(session, slug)
    if not _member_can_access_recording(session, member, tag.id):
        abort(403)

    recording_root = Path(current_app.config["RECORDING_PATH"])
    if filename not in list_format_files(recording_root, slug, ext):
        abort(404)

    meta = session.scalar(
        select(RecordingFile).where(
            RecordingFile.tag_id == tag.id,
            RecordingFile.filename == filename,
        )
    )

    mismatch_cb = make_checksum_mismatch_handler()
    stream = stream_with_sha256_check(
        iter_track_bytes(recording_root, slug, filename),
        recording_file_id=meta.id if meta is not None else None,
        expected_sha256=meta.sha256 if meta is not None else None,
        expected_size=meta.size if meta is not None else None,
        on_mismatch=mismatch_cb,
    )
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
    }
    if meta is not None and meta.checksum_ok:
        headers["Content-Length"] = str(meta.size)

    return Response(
        stream,
        mimetype=AUDIO_MIMETYPES[ext],
        headers=headers,
        direct_passthrough=True,
    )


@bp.route("/recording_form.html", methods=["GET", "POST"])
@login_required
def recording_form():
    member = get_current_member()
    assert member is not None
    if member.subscription_active:
        flash("Dein Voll-Abo umfasst bereits das gesamte Aufnahmen-Archiv.", "info")
        return redirect(url_for("member.recordings"))

    session = get_db()
    owned_tag_ids = set(
        session.scalars(
            select(Recording.tag_id).where(Recording.member_id == member.id)
        ).all()
    )
    buyable_tags = [
        t
        for t in session.scalars(
            select(Tag)
            .join(Instance, Tag.instance_id == Instance.id)
            .where(
                Instance.name == current_app.config["INSTANCE_NAME"],
                Tag.recording.is_not(None),
                Tag.recording != "",
            )
            .order_by(desc(Tag.id))
        ).all()
        if t.id not in owned_tag_ids
    ]

    if not buyable_tags:
        flash("Du hast bereits Zugriff auf alle verfügbaren Einzelaufnahmen.", "info")
        return redirect(url_for("member.recordings"))

    form = SingleRecordingOrderForm()
    form.recording.choices = [
        make_select_choice(
            t.recording or "",
            _split_tag_description(t)[0],
        )
        for t in buyable_tags
    ]

    if request.method == "GET":
        preselect = (request.args.get("recording") or "").strip()
        if any((t.recording or "") == preselect for t in buyable_tags):
            form.recording.data = preselect

    if form.validate_on_submit():
        selected_slug = (form.recording.data or "").strip()
        chosen_tag = next(
            (t for t in buyable_tags if (t.recording or "") == selected_slug),
            None,
        )
        if chosen_tag is None:
            form.recording.errors.append("Ungültige Auswahl.")
        else:
            price = int(current_app.config["RECORDING_PRICE"])
            session.add(
                Recording(
                    member_id=member.id,
                    tag_id=chosen_tag.id,
                    account_holder=(form.holder.data or "").strip(),
                    account_iban=(form.iban.data or "").strip(),
                    account_bic=(form.bic.data or "").strip(),
                    amount=price,
                )
            )
            session.commit()
            title, _ = _split_tag_description(chosen_tag)
            flash(
                f"Die Aufnahme „{title}“ wurde freigeschaltet ({price}\u00a0€ per SEPA-Lastschrift zum Jahresende).",
                "success",
            )
            return redirect(url_for("member.recordings"))

    return render_template(
        "member/recording_form.html",
        form=form,
        recording_price=current_app.config["RECORDING_PRICE"],
    )


@bp.route("/subscription_form.html", methods=["GET", "POST"])
@login_required
def subscription_form():
    member = get_current_member()
    assert member is not None
    if member.subscription_active:
        flash("Dein Aufnahmen-Voll-Abo ist bereits aktiv.", "info")
        return redirect(url_for("member.recordings"))

    form = SubscriptionOrderForm()
    if form.validate_on_submit():
        session = get_db()
        initial_amount = int(current_app.config["SUBSCRIPTION_INITIAL"])
        new_pw = passwd_helper.generate_alphanumeric()

        member.subscription_holder = (form.holder.data or "").strip()
        member.subscription_iban = (form.iban.data or "").strip()
        member.subscription_bic = (form.bic.data or "").strip()
        member.subscription_active = True
        member.subscription_pw = new_pw
        session.add(
            Subscription(
                member_id=member.id,
                amount=initial_amount,
            )
        )
        update_webdav_password(
            str(current_app.config["HTPASSWD_BIN"]),
            Path(current_app.config["SUBSCRIPTION_PASSWDFILE"]),
            member.id,
            new_pw,
        )
        session.commit()
        flash(
            "Dein Aufnahmen-Voll-Abo ist ab sofort aktiv! Unten findest Du Deine WebDAV-Zugangsdaten und das komplette Archiv.",
            "success",
        )
        return redirect(url_for("member.recordings"))

    return render_template(
        "member/subscription_form.html",
        form=form,
        subscription_initial=current_app.config["SUBSCRIPTION_INITIAL"],
        subscription_annual=current_app.config["SUBSCRIPTION_ANNUAL"],
    )


@bp.route("/subscription_bank.html", methods=["GET", "POST"])
@login_required
def subscription_bank():
    member = get_current_member()
    assert member is not None
    if not member.subscription_active:
        return redirect(url_for("member.recordings"))

    # Intentionally start with blank fields on GET so stored IBAN/BIC is never rendered in HTML
    form = SubscriptionBankUpdateForm()
    if form.validate_on_submit():
        session = get_db()
        member.subscription_holder = (form.holder.data or "").strip()
        member.subscription_iban = (form.iban.data or "").strip()
        member.subscription_bic = (form.bic.data or "").strip()
        session.commit()
        flash(
            "Deine neue Kontoverbindung für das Aufnahmen-Abo wurde gespeichert.",
            "success",
        )
        return redirect(url_for("member.recordings"))

    return render_template(
        "member/subscription_bank.html",
        form=form,
        masked_iban=mask_iban_x(member.subscription_iban or ""),
        current_holder=(member.subscription_holder or "").strip(),
    )


@bp.route("/subscription_cancel.html", methods=["GET", "POST"])
@login_required
def subscription_cancel():
    member = get_current_member()
    assert member is not None
    if not member.subscription_active:
        return redirect(url_for("member.recordings"))

    year = datetime.date.today().year
    form = SubscriptionCancelForm()
    if form.validate_on_submit():
        to_addr = current_app.config["FROM_EMAIL"]
        member_emails = [
            addr.strip()
            for addr in (member.email or "").split(",")
            if addr.strip()
        ]
        note_text = (form.note.data or "").strip()
        lines = [
            f"Kündigung Aufnahmen-Abonnement zum Jahresende (31.12.{year})",
            "",
            f"Mitglied: {member.firstname} {member.lastname} (ID {member.id}, WebDAV m{member.id})",
            f"Mandatsreferenz: m{member.id}-abo",
            f"E-Mail: {', '.join(member_emails) if member_emails else '(keine hinterlegt)'}",
            f"Zeitpunkt: {datetime.datetime.now().strftime('%d.%m.%Y %H:%M:%S')}",
            f"Wirksam zum: 31.12.{year} (das laufende Jahr {year} wird beim Jahresabschluss noch regulär abgerechnet)",
        ]
        if note_text:
            lines.extend(["", "Nachricht des Mitglieds:", note_text])

        if not current_app.config.get("DEV", True):
            msg = EmailMessage()
            msg["Subject"] = (
                f"SOC Aufnahmen-Abo Kündigung zum 31.12.{year} "
                f"(m{member.id} {member.firstname} {member.lastname})"
            )
            msg["From"] = to_addr
            msg["To"] = to_addr
            if member_emails:
                msg["Reply-To"] = member_emails[0]
            msg["Date"] = formatdate(localtime=True)
            msg.set_content("\n".join(lines) + "\n")
            with smtplib.SMTP("localhost") as smtp:
                smtp.send_message(msg, from_addr=to_addr, to_addrs=[to_addr])

        flash(
            f"Deine Kündigung des Aufnahmen-Abos zum 31.12.{year} wurde an die Chorverwaltung übermittelt. "
            f"Bis zum Jahresende behältst Du vollen Zugriff (der Beitrag für {year} wird beim Jahresabschluss noch regulär abgerechnet).",
            "success",
        )
        return redirect(url_for("member.recordings"))

    return render_template(
        "member/subscription_cancel.html",
        form=form,
        cancel_year=year,
    )


def _get_photo_album_tag_or_404(session, tag_name: str) -> Tag:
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


NON_PROJECT_TAG_NAMES = frozenset(
    {"admin", "Verein", "inaktiv", "verstorben", *VOICE_NAMES}
)


def _visible_photo_labels_for_member(
    photo: Photo,
    *,
    viewer_enabled: bool,
    opted_out_ids: set[int],
) -> list[dict[str, int | str]]:
    """Return read-only yellow hover boxes for the member concert viewer."""
    if not viewer_enabled:
        return []
    if photo.faces:
        out: list[dict[str, int | str]] = []
        for f in sorted(photo.faces, key=lambda x: (x.left, x.top, x.id)):
            if (
                f.discarded
                or f.member_id is None
                or f.member is None
                or f.member_id in opted_out_ids
            ):
                continue
            out.append(
                {
                    "left": f.left,
                    "top": f.top,
                    "width": f.width,
                    "height": f.height,
                    "text": f"{f.member.firstname} {f.member.lastname}",
                }
            )
        return out
    return [
        scale_legacy_label_to_full_pixels(photo, lbl)
        for lbl in sorted(photo.labels, key=lambda l: (l.left, l.top, l.id))
    ]


@bp.route("/photos")
@bp.route("/photos/")
@login_required
def photos_redirect() -> Response:
    return redirect(url_for("member.photos"))


@bp.route("/whoiswho-faq.html")
@login_required
def whoiswho_faq() -> str:
    return render_template("member/whoiswho_faq.html")


@bp.route("/photos.html")
@login_required
def photos() -> str:
    member = get_current_member()
    assert member is not None
    session = get_db()

    inst = session.scalar(
        select(Instance).where(
            Instance.name == current_app.config["INSTANCE_NAME"]
        )
    )
    if inst is None:
        abort(404)

    my_pref = session.get(MemberWhoiswho, member.id)
    whoiswho_on = is_whoiswho_enabled(my_pref)
    opted_out_ids = load_opted_out_member_ids(session, inst.id)

    # All concert/project tags (newest first) for Who-is-Who search
    project_tags = [
        t
        for t in session.scalars(
            select(Tag)
            .where(Tag.instance_id == inst.id, Tag.visible.is_(True))
            .order_by(desc(Tag.id))
        ).all()
        if t.name not in NON_PROJECT_TAG_NAMES
    ]

    selected_project_name = (request.args.get("project") or "").strip()
    selected_project: Tag | None = None
    if project_tags:
        selected_project = next(
            (t for t in project_tags if t.name == selected_project_name),
            project_tags[0],
        )

    raw_voice = (request.args.get("voice") or "").strip()
    selected_voice = raw_voice if raw_voice in VOICE_NAMES else ""

    participants_view: list[dict] = []
    my_faces_view: list[dict] = []
    if whoiswho_on:
        if selected_project is not None:
            proj_members = session.scalars(
                select(Member)
                .join(
                    member_tag_table,
                    member_tag_table.c.member_id == Member.id,
                )
                .options(
                    selectinload(Member.tags),
                    selectinload(Member.whoiswho),
                )
                .where(member_tag_table.c.tag_id == selected_project.id)
                .order_by(Member.lastname, Member.firstname, Member.id)
            ).all()
            for pm in proj_members:
                v_name = pm.voice_name or ""
                if selected_voice and v_name != selected_voice:
                    continue
                pm_pref = pm.whoiswho
                has_real_avatar = bool(
                    pm.id not in opted_out_ids
                    and pm_pref is not None
                    and pm_pref.avatar_jpeg is not None
                )
                participants_view.append(
                    {
                        "member": pm,
                        "voice": v_name,
                        "has_avatar": has_real_avatar,
                        "avatar_v": (
                            pm_pref.avatar_sha256[:12]
                            if has_real_avatar and pm_pref and pm_pref.avatar_sha256
                            else "placeholder"
                        ),
                    }
                )

        own_faces = session.scalars(
            select(PhotoFace)
            .join(Photo, PhotoFace.photo_id == Photo.id)
            .join(Tag, Photo.tag_id == Tag.id)
            .options(
                defer(PhotoFace.embedding),
                defer(PhotoFace.landmarks),
                selectinload(PhotoFace.photo).selectinload(Photo.tag),
            )
            .where(
                Tag.instance_id == inst.id,
                PhotoFace.member_id == member.id,
                PhotoFace.discarded.is_(False),
            )
            .order_by(desc(Tag.id), Photo.name, PhotoFace.left)
        ).all()
        for f in own_faces:
            p_title, p_season = _split_tag_description(f.photo.tag)
            my_faces_view.append(
                {
                    "face": f,
                    "photo": f.photo,
                    "tag": f.photo.tag,
                    "project_title": p_title,
                    "project_season": p_season,
                    "is_self_confirmed": f.confirmed_by_id == member.id,
                    "is_selected_avatar": bool(
                        my_pref is not None
                        and my_pref.avatar_source == "face"
                        and my_pref.avatar_face_id == f.id
                    ),
                }
            )

    photo_counts = dict(
        session.execute(
            select(Photo.tag_id, func.count(Photo.id))
            .join(Tag, Photo.tag_id == Tag.id)
            .where(Tag.instance_id == inst.id)
            .group_by(Photo.tag_id)
        ).all()
    )

    albums = []
    if photo_counts:
        tag_id_list = list(photo_counts.keys())
        tags = session.scalars(
            select(Tag)
            .where(Tag.id.in_(tag_id_list))
            .order_by(desc(Tag.id))
        ).all()

        labeled_by_tag: dict[int, list[dict[str, int | str]]] = {}
        if whoiswho_on:
            photos_with_any_faces = set(
                session.scalars(
                    select(PhotoFace.photo_id)
                    .join(Photo, PhotoFace.photo_id == Photo.id)
                    .where(Photo.tag_id.in_(tag_id_list))
                    .distinct()
                ).all()
            )

            face_rows = session.execute(
                select(Photo.tag_id, Photo.name, func.count(PhotoFace.id))
                .join(PhotoFace, PhotoFace.photo_id == Photo.id)
                .where(
                    Photo.tag_id.in_(tag_id_list),
                    PhotoFace.discarded.is_(False),
                    PhotoFace.member_id.is_not(None),
                    *(
                        [PhotoFace.member_id.not_in(opted_out_ids)]
                        if opted_out_ids
                        else []
                    ),
                )
                .group_by(Photo.tag_id, Photo.name)
                .order_by(Photo.name)
            ).all()
            for t_id, p_name, cnt in face_rows:
                labeled_by_tag.setdefault(int(t_id), []).append(
                    {"name": p_name, "label_count": int(cnt)}
                )

            legacy_stmt = (
                select(Photo.tag_id, Photo.name, func.count(PhotoLabel.id))
                .join(PhotoLabel, PhotoLabel.photo_id == Photo.id)
                .where(Photo.tag_id.in_(tag_id_list))
            )
            if photos_with_any_faces:
                legacy_stmt = legacy_stmt.where(
                    Photo.id.not_in(photos_with_any_faces)
                )
            legacy_rows = session.execute(
                legacy_stmt.group_by(Photo.tag_id, Photo.name).order_by(Photo.name)
            ).all()
            for t_id, p_name, cnt in legacy_rows:
                labeled_by_tag.setdefault(int(t_id), []).append(
                    {"name": p_name, "label_count": int(cnt)}
                )
            for entries in labeled_by_tag.values():
                entries.sort(key=lambda d: str(d["name"]))

        for t in tags:
            cnt = int(photo_counts.get(t.id, 0))
            work_title, season_label = _split_tag_description(t)
            albums.append(
                {
                    "tag": t,
                    "title": work_title,
                    "season": season_label,
                    "photographer": (t.photographer or "").strip(),
                    "photo_count": cnt,
                    "page_count": max(
                        1, (cnt + PHOTOS_PER_PAGE - 1) // PHOTOS_PER_PAGE
                    ),
                    "labeled_photos": labeled_by_tag.get(t.id, []),
                }
            )

    my_avatar_v = (
        my_pref.avatar_sha256[:12]
        if whoiswho_on
        and my_pref is not None
        and my_pref.avatar_jpeg is not None
        and my_pref.avatar_sha256
        else "placeholder"
    )
    my_avatar_source = (
        my_pref.avatar_source
        if my_pref is not None and my_pref.avatar_jpeg is not None
        else "none"
    )

    return render_template(
        "member/photos.html",
        albums=albums,
        whoiswho_on=whoiswho_on,
        project_tags=[
            {
                "tag": pt,
                "title": _split_tag_description(pt)[0],
                "season": _split_tag_description(pt)[1],
            }
            for pt in project_tags
        ],
        selected_project=selected_project,
        selected_voice=selected_voice,
        voice_names=VOICE_NAMES,
        participants=participants_view,
        my_faces=my_faces_view,
        my_avatar_v=my_avatar_v,
        my_avatar_source=my_avatar_source,
    )


@bp.route("/whoiswho/toggle", methods=["POST"])
@login_required
def whoiswho_toggle() -> Response:
    member = get_current_member()
    assert member is not None
    session = get_db()
    enable = request.form.get("enabled") == "1"

    pref = session.get(MemberWhoiswho, member.id)
    if pref is None:
        pref = MemberWhoiswho(
            member_id=member.id,
            enabled=enable,
            avatar_source="auto",
        )
        session.add(pref)
    else:
        pref.enabled = enable
        pref.updated_at = datetime.datetime.now()

    if not enable:
        session.execute(
            delete(PhotoEditLock).where(PhotoEditLock.member_id == member.id)
        )
        # Clear any unfixed automatic matches for this member immediately
        for f in session.scalars(
            select(PhotoFace).where(
                PhotoFace.member_id == member.id,
                PhotoFace.confirmed_by_id.is_(None),
            )
        ).all():
            f.member_id = None
            f.match_score = None
        session.flush()
        flash(
            "Who-is-Who ist für Dich deaktiviert. Dein Porträt und Deine Foto-Markierungen sind ausgeblendet.",
            "info",
        )
    else:
        session.flush()
        refresh_member_avatar(session, member.id)
        flash("Who-is-Who ist wieder aktiviert.", "success")

    session.commit()
    return redirect(url_for("member.photos"))


@bp.route("/whoiswho/avatar/<int:member_id>")
@login_required
def whoiswho_avatar(member_id: int) -> Response:
    viewer = get_current_member()
    assert viewer is not None
    session = get_db()

    viewer_pref = session.get(MemberWhoiswho, viewer.id)
    if not is_whoiswho_enabled(viewer_pref):
        abort(403)

    target = session.scalar(
        select(Member)
        .join(Instance, Member.instance_id == Instance.id)
        .options(selectinload(Member.whoiswho))
        .where(
            Instance.name == current_app.config["INSTANCE_NAME"],
            Member.id == member_id,
        )
    )
    if target is None:
        abort(404)

    t_pref = target.whoiswho
    if (
        is_whoiswho_enabled(t_pref)
        and t_pref is not None
        and t_pref.avatar_jpeg is not None
    ):
        etag = f'"{t_pref.avatar_sha256 or member_id}"'
        if request.if_none_match.contains(t_pref.avatar_sha256 or str(member_id)):
            return Response(status=304, headers={"ETag": etag})
        return Response(
            t_pref.avatar_jpeg,
            mimetype="image/jpeg",
            headers={
                "Cache-Control": "private, max-age=3600",
                "ETag": etag,
            },
        )

    return Response(
        PLACEHOLDER_AVATAR_SVG,
        mimetype="image/svg+xml",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@bp.route("/whoiswho/face/<int:face_id>/crop.jpg")
@login_required
def whoiswho_face_crop(face_id: int) -> Response:
    viewer = get_current_member()
    assert viewer is not None
    session = get_db()

    viewer_pref = session.get(MemberWhoiswho, viewer.id)
    if not is_whoiswho_enabled(viewer_pref) and not viewer.is_admin:
        abort(403)

    face = session.scalar(
        select(PhotoFace)
        .join(Photo, PhotoFace.photo_id == Photo.id)
        .join(Tag, Photo.tag_id == Tag.id)
        .join(Instance, Tag.instance_id == Instance.id)
        .options(
            defer(PhotoFace.embedding),
            defer(PhotoFace.landmarks),
            selectinload(PhotoFace.photo).selectinload(Photo.tag),
        )
        .where(
            Instance.name == current_app.config["INSTANCE_NAME"],
            PhotoFace.id == face_id,
            PhotoFace.discarded.is_(False),
        )
    )
    if face is None:
        abort(404)
    if face.member_id != viewer.id and not viewer.is_admin:
        abort(403)

    tile_root = Path(current_app.config["TILE_PATH"])
    tile_size = int(current_app.config["TILE_SIZE"])
    jpeg = render_face_crop_jpeg(
        face.photo, face, tile_root=tile_root, tile_size=tile_size
    )
    if jpeg is None:
        return Response(PLACEHOLDER_AVATAR_SVG, mimetype="image/svg+xml")

    return Response(
        jpeg,
        mimetype="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@bp.route("/whoiswho/avatar/upload", methods=["POST"])
@login_required
def whoiswho_avatar_upload() -> Response:
    member = get_current_member()
    assert member is not None
    session = get_db()

    pref = session.get(MemberWhoiswho, member.id)
    if not is_whoiswho_enabled(pref):
        abort(403)

    upload = request.files.get("avatar_file")
    if upload is None or not upload.filename:
        flash("Bitte zuerst eine Bilddatei auswählen.", "warning")
        return redirect(url_for("member.photos") + "#mein-whoiswho")

    try:
        jpeg_bytes, sha_hex = encode_custom_upload_avatar_jpeg(upload.read())
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("member.photos") + "#mein-whoiswho")

    now = datetime.datetime.now()
    if pref is None:
        pref = MemberWhoiswho(
            member_id=member.id,
            enabled=True,
            avatar_source="upload",
        )
        session.add(pref)

    pref.avatar_source = "upload"
    pref.avatar_face_id = None
    pref.avatar_jpeg = jpeg_bytes
    pref.avatar_sha256 = sha_hex
    pref.updated_at = now
    session.commit()
    flash(
        "Dein eigenes Avatar-Bild wurde gespeichert (ausschließlich zur Anzeige – es wird kein Erkennungsvektor daraus berechnet).",
        "success",
    )
    return redirect(url_for("member.photos") + "#mein-whoiswho")


@bp.route("/whoiswho/avatar/reset", methods=["POST"])
@login_required
def whoiswho_avatar_reset() -> Response:
    member = get_current_member()
    assert member is not None
    session = get_db()

    pref = session.get(MemberWhoiswho, member.id)
    if pref is not None:
        pref.avatar_source = "auto"
        pref.avatar_face_id = None
        pref.avatar_jpeg = None
        pref.avatar_sha256 = None
        pref.updated_at = datetime.datetime.now()
        session.flush()
        refresh_member_avatar(session, member.id, force=True)
        session.commit()
    flash("Avatar wurde auf die automatische Konzertfoto-Auswahl zurückgesetzt.", "info")
    return redirect(url_for("member.photos") + "#mein-whoiswho")


@bp.route("/whoiswho/face/<int:face_id>/action", methods=["POST"])
@login_required
def whoiswho_own_face_action(face_id: int) -> Response:
    member = get_current_member()
    assert member is not None
    session = get_db()

    pref = session.get(MemberWhoiswho, member.id)
    if not is_whoiswho_enabled(pref):
        abort(403)

    action = (request.form.get("action") or "").strip()
    if action not in ("confirm", "set_avatar", "not_me", "discard"):
        abort(400)

    face = session.scalar(
        select(PhotoFace)
        .join(Photo, PhotoFace.photo_id == Photo.id)
        .join(Tag, Photo.tag_id == Tag.id)
        .join(Instance, Tag.instance_id == Instance.id)
        .where(
            Instance.name == current_app.config["INSTANCE_NAME"],
            PhotoFace.id == face_id,
            PhotoFace.discarded.is_(False),
        )
    )
    if face is None:
        abort(404)
    if face.member_id != member.id:
        abort(403)

    if action == "confirm":
        face.confirmed_by_id = member.id
        session.flush()
        refresh_member_avatar(session, member.id)
        flash("Ausschnitt als „Das bin ich“ bestätigt.", "success")
    elif action == "set_avatar":
        face.confirmed_by_id = member.id
        if pref is None:
            pref = MemberWhoiswho(
                member_id=member.id,
                enabled=True,
                avatar_source="face",
            )
            session.add(pref)
        pref.avatar_source = "face"
        pref.avatar_face_id = face.id
        pref.avatar_jpeg = None
        pref.avatar_sha256 = None
        session.flush()
        refresh_member_avatar(session, member.id, force=True)
        flash("Dieser Konzertfoto-Ausschnitt wird jetzt als Dein Avatar verwendet.", "success")
    elif action == "not_me":
        face.member_id = None
        face.confirmed_by_id = None
        face.match_score = None
        existing_ex = session.get(PhotoFaceExclusion, (face.id, member.id))
        if existing_ex is None:
            session.add(
                PhotoFaceExclusion(face_id=face.id, member_id=member.id)
            )
        session.flush()
        refresh_member_avatar(session, member.id, force=True)
        flash("Zuordnung entfernt (dieser Ausschnitt wird Dir nicht erneut zugeordnet).", "info")
    elif action == "discard":
        face.discarded = True
        face.member_id = None
        face.confirmed_by_id = None
        face.match_score = None
        session.flush()
        refresh_member_avatar(session, member.id, force=True)
        flash("Ungeeigneter Ausschnitt wurde verworfen.", "info")

    session.commit()
    return redirect(url_for("member.photos") + "#mein-whoiswho")


def _collab_summary_for_photo(
    photo: Photo,
    *,
    viewer_enabled: bool,
) -> tuple[int, int]:
    """Return (unmatched_count, unfixed_auto_count) among non-discarded PhotoFace rows."""
    if not viewer_enabled or not photo.faces:
        return (0, 0)
    unmatched = 0
    unfixed = 0
    for f in photo.faces:
        if f.discarded:
            continue
        if f.member_id is None:
            unmatched += 1
        elif f.confirmed_by_id is None:
            unfixed += 1
    return (unmatched, unfixed)


def _serialize_collab_faces(
    photo: Photo,
    *,
    viewer_id: int,
    opted_out_ids: set[int],
) -> list[dict]:
    out: list[dict] = []
    for f in sorted(photo.faces, key=lambda x: (x.left, x.top, x.id)):
        if f.discarded:
            continue
        is_fixed_by_other = (
            f.confirmed_by_id is not None and f.confirmed_by_id != viewer_id
        )
        is_opted_out_target = (
            f.member_id is not None and f.member_id in opted_out_ids
        )
        locked = is_fixed_by_other or is_opted_out_target
        visible_name = (
            f"{f.member.firstname} {f.member.lastname}"
            if f.member is not None and not is_opted_out_target
            else None
        )
        out.append(
            {
                "id": f.id,
                "left": f.left,
                "top": f.top,
                "width": f.width,
                "height": f.height,
                "member_id": f.member_id if not is_opted_out_target else None,
                "member_name": visible_name,
                "confirmed": f.confirmed_by_id is not None,
                "locked": locked,
            }
        )
    return out


@bp.route("/photos/<tag_name>/")
@bp.route("/photos/<tag_name>/index.html")
@login_required
def photos_album(tag_name: str) -> str:
    viewer = get_current_member()
    assert viewer is not None
    session = get_db()
    tag = _get_photo_album_tag_or_404(session, tag_name)
    work_title, season_label = _split_tag_description(tag)

    viewer_pref = session.get(MemberWhoiswho, viewer.id)
    viewer_enabled = is_whoiswho_enabled(viewer_pref)
    opted_out_ids = (
        load_opted_out_member_ids(session, tag.instance_id)
        if viewer_enabled
        else set()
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
            .options(
                selectinload(Photo.labels),
                selectinload(Photo.faces).options(
                    defer(PhotoFace.embedding),
                    defer(PhotoFace.landmarks),
                    selectinload(PhotoFace.member),
                ),
            )
            .where(Photo.tag_id == tag.id, Photo.name == photo_param)
        )
        if photo is None:
            abort(404)

        prev_photo = (
            {"name": photo_names[target_idx - 1]} if target_idx > 0 else None
        )
        next_photo = (
            {"name": photo_names[target_idx + 1]}
            if target_idx + 1 < len(photo_names)
            else None
        )
        return_page = (target_idx // PHOTOS_PER_PAGE) + 1

        tile_root = Path(current_app.config["TILE_PATH"])
        tile_size = int(current_app.config["TILE_SIZE"])
        tiles_ready = has_tile_pyramid(tile_root, photo.hash)
        max_zoom = compute_max_zoom(photo.width, photo.height, tile_size)

        scaled_labels = _visible_photo_labels_for_member(
            photo,
            viewer_enabled=viewer_enabled,
            opted_out_ids=opted_out_ids,
        )
        unmatched_cnt, unfixed_cnt = _collab_summary_for_photo(
            photo, viewer_enabled=viewer_enabled
        )
        collab_available = bool(
            viewer_enabled and (unmatched_cnt > 0 or unfixed_cnt > 0)
        )

        size_label = format_filesize(photo.size)
        size_bytes_label = format_exact_bytes(photo.size)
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
            "title": work_title,
            "season": season_label or "",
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
            "downloadUrl": url_for(
                "member.photo_file",
                tag_name=tag.name,
                photo_name=photo.name,
                download=1,
            ),
            "albumBackUrl": url_for(
                "member.photos_album",
                tag_name=tag.name,
                page=return_page if return_page > 1 else None,
            ),
            "selfUrl": url_for(
                "member.photos_album", tag_name=tag.name, photo=photo.name
            ),
            "prevPhoto": (
                {
                    "name": prev_photo["name"],
                    "url": url_for(
                        "member.photos_album",
                        tag_name=tag.name,
                        photo=prev_photo["name"],
                    ),
                }
                if prev_photo
                else None
            ),
            "nextPhoto": (
                {
                    "name": next_photo["name"],
                    "url": url_for(
                        "member.photos_album",
                        tag_name=tag.name,
                        photo=next_photo["name"],
                    ),
                }
                if next_photo
                else None
            ),
            "sizeLabel": size_label,
            "sizeBytesLabel": size_bytes_label,
            "labels": scaled_labels,
            "collab": {
                "available": collab_available,
                "unmatchedCount": unmatched_cnt,
                "unfixedCount": unfixed_cnt,
                "lockUrl": url_for(
                    "member.photo_collab_lock_json", tag_name=tag.name
                ),
                "assignUrl": url_for(
                    "member.photo_collab_assign_json", tag_name=tag.name
                ),
                "releaseUrl": url_for(
                    "member.photo_collab_release_json", tag_name=tag.name
                ),
            },
        }
        if request.args.get("json") == "1":
            return jsonify(viewer_payload)

        return render_template(
            "member/photo.html",
            tag=tag,
            title=work_title,
            season=season_label,
            photo=photo,
            photo_index=target_idx + 1,
            total_photos=len(photo_names),
            prev_photo=prev_photo,
            next_photo=next_photo,
            return_page=return_page,
            tiles_ready=tiles_ready,
            tile_size=tile_size,
            max_zoom=max_zoom,
            size_label=size_label,
            size_bytes_label=size_bytes_label,
            scaled_labels=scaled_labels,
            viewer_payload=viewer_payload,
        )

    total_count = (
        session.scalar(
            select(func.count(Photo.id)).where(Photo.tag_id == tag.id)
        )
        or 0
    )
    if total_count == 0:
        abort(404)

    total_pages = max(1, (total_count + PHOTOS_PER_PAGE - 1) // PHOTOS_PER_PAGE)
    raw_page = request.args.get("page", 1, type=int)
    page = 1 if raw_page is None or raw_page < 1 else min(raw_page, total_pages)

    page_photos = session.scalars(
        select(Photo)
        .where(Photo.tag_id == tag.id)
        .order_by(Photo.name)
        .limit(PHOTOS_PER_PAGE)
        .offset((page - 1) * PHOTOS_PER_PAGE)
    ).all()

    p_ids = [p.id for p in page_photos]
    counts_by_pid: dict[int, int] = {}
    if p_ids and viewer_enabled:
        photos_with_faces = set(
            session.scalars(
                select(PhotoFace.photo_id)
                .where(PhotoFace.photo_id.in_(p_ids))
                .distinct()
            ).all()
        )
        face_counts = dict(
            session.execute(
                select(PhotoFace.photo_id, func.count(PhotoFace.id))
                .where(
                    PhotoFace.photo_id.in_(p_ids),
                    PhotoFace.discarded.is_(False),
                    PhotoFace.member_id.is_not(None),
                    *(
                        [PhotoFace.member_id.not_in(opted_out_ids)]
                        if opted_out_ids
                        else []
                    ),
                )
                .group_by(PhotoFace.photo_id)
            ).all()
        )
        counts_by_pid.update({int(k): int(v) for k, v in face_counts.items()})

        unmigrated_pids = [pid for pid in p_ids if pid not in photos_with_faces]
        if unmigrated_pids:
            leg_counts = dict(
                session.execute(
                    select(PhotoLabel.photo_id, func.count(PhotoLabel.id))
                    .where(PhotoLabel.photo_id.in_(unmigrated_pids))
                    .group_by(PhotoLabel.photo_id)
                ).all()
            )
            for k, v in leg_counts.items():
                counts_by_pid[int(k)] = int(v)

    items = [
        {
            "photo": p,
            "label_count": int(counts_by_pid.get(p.id, 0)),
            "size_label": format_filesize(p.size),
        }
        for p in page_photos
    ]
    start_idx = (page - 1) * PHOTOS_PER_PAGE + 1
    end_idx = min(page * PHOTOS_PER_PAGE, total_count)

    return render_template(
        "member/album.html",
        tag=tag,
        title=work_title,
        season=season_label,
        items=items,
        page=page,
        total_pages=total_pages,
        total_count=total_count,
        start_idx=start_idx,
        end_idx=end_idx,
        page_window=_pagination_window(page, total_pages),
    )


@bp.route("/photos/<tag_name>/collab/lock.json", methods=["POST"])
@login_required
def photo_collab_lock_json(tag_name: str):
    viewer = get_current_member()
    assert viewer is not None
    session = get_db()

    viewer_pref = session.get(MemberWhoiswho, viewer.id)
    if not is_whoiswho_enabled(viewer_pref):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Bitte aktiviere zuerst Who-is-Who, um Beschriftungen zu bearbeiten.",
                }
            ),
            403,
        )

    payload = request.get_json(silent=True) or {}
    photo_name = str(payload.get("photo_name") or "").strip()
    tag = _get_photo_album_tag_or_404(session, tag_name)
    photo = session.scalar(
        select(Photo)
        .options(
            selectinload(Photo.faces).options(
                defer(PhotoFace.embedding),
                defer(PhotoFace.landmarks),
                selectinload(PhotoFace.member),
            )
        )
        .where(Photo.tag_id == tag.id, Photo.name == photo_name)
    )
    if photo is None:
        abort(404)

    now = datetime.datetime.now()
    acquired, lock = acquire_or_refresh_photo_lock(
        session, photo.id, viewer.id, now=now
    )
    if not acquired:
        rem_sec = max(1, int((lock.expires_at - now).total_seconds()))
        holder_name = (
            f"{lock.member.firstname} {lock.member.lastname}"
            if lock.member is not None
            else "einem anderen Mitglied"
        )
        rem_min = max(1, (rem_sec + 59) // 60)
        return (
            jsonify(
                {
                    "ok": False,
                    "locked_by": holder_name,
                    "remaining_seconds": rem_sec,
                    "error": (
                        f"Dieses Foto wird gerade von {holder_name} bearbeitet "
                        f"(noch ca. {rem_min}\u00a0Min. reserviert)."
                    ),
                }
            ),
            409,
        )

    opted_out_ids = load_opted_out_member_ids(session, tag.instance_id)
    participants = load_tag_participants(
        session,
        tag.id,
        instance_id=tag.instance_id,
        exclude_member_ids=opted_out_ids,
    )

    session.commit()
    rem_sec = max(1, int((lock.expires_at - now).total_seconds()))
    return jsonify(
        {
            "ok": True,
            "remaining_seconds": rem_sec,
            "participants": participants,
            "collab_faces": _serialize_collab_faces(
                photo, viewer_id=viewer.id, opted_out_ids=opted_out_ids
            ),
        }
    )


@bp.route("/photos/<tag_name>/collab/assign.json", methods=["POST"])
@login_required
def photo_collab_assign_json(tag_name: str):
    viewer = get_current_member()
    assert viewer is not None
    session = get_db()

    viewer_pref = session.get(MemberWhoiswho, viewer.id)
    if not is_whoiswho_enabled(viewer_pref):
        abort(403)

    payload = request.get_json(silent=True) or {}
    photo_name = str(payload.get("photo_name") or "").strip()
    action = str(payload.get("action") or "assign").strip()
    if action not in ("assign", "clear"):
        abort(400)
    try:
        face_id = int(payload["face_id"])
    except (KeyError, TypeError, ValueError):
        abort(400)

    tag = _get_photo_album_tag_or_404(session, tag_name)
    photo = session.scalar(
        select(Photo)
        .options(
            selectinload(Photo.labels),
            selectinload(Photo.faces).options(
                defer(PhotoFace.embedding),
                defer(PhotoFace.landmarks),
                selectinload(PhotoFace.member),
            ),
        )
        .where(Photo.tag_id == tag.id, Photo.name == photo_name)
    )
    if photo is None:
        abort(404)

    now = datetime.datetime.now()
    lock = session.get(PhotoEditLock, photo.id)
    if lock is None or lock.member_id != viewer.id or lock.expires_at <= now:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Die 5-Minuten-Bearbeitungszeit ist abgelaufen. Bitte erneut starten.",
                }
            ),
            409,
        )

    face = next((f for f in photo.faces if f.id == face_id and not f.discarded), None)
    if face is None:
        abort(404)

    opted_out_ids = load_opted_out_member_ids(session, tag.instance_id)
    if (
        face.confirmed_by_id is not None and face.confirmed_by_id != viewer.id
    ) or (face.member_id is not None and face.member_id in opted_out_ids):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Bereits bestätigte Zuordnungen können hier nicht überschrieben werden.",
                }
            ),
            403,
        )

    touched_mids: set[int] = set()
    if face.member_id is not None:
        touched_mids.add(face.member_id)

    if action == "assign":
        try:
            target_mid = int(payload["member_id"])
        except (KeyError, TypeError, ValueError):
            abort(400)

        if target_mid in opted_out_ids:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Diese Person nimmt nicht am Who-is-Who teil.",
                    }
                ),
                400,
            )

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
                        "error": "Nur Teilnehmerinnen und Teilnehmer dieses Projekts können ausgewählt werden.",
                    }
                ),
                400,
            )

        if any(
            f.id != face.id and f.member_id == target_mid for f in photo.faces
        ):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Diese Person ist auf diesem Foto bereits zugeordnet.",
                    }
                ),
                400,
            )

        target_member = session.get(Member, target_mid)
        assert target_member is not None
        face.member_id = target_mid
        face.member = target_member
        face.confirmed_by_id = viewer.id
        face.match_score = 1.0
        touched_mids.add(target_mid)
    else:
        face.member_id = None
        face.member = None
        face.confirmed_by_id = None
        face.match_score = None

    # Reset 5-minute lock timer on every edit!
    _, lock = acquire_or_refresh_photo_lock(
        session, photo.id, viewer.id, now=now
    )
    session.flush()
    if touched_mids:
        refresh_avatars_for_members(session, touched_mids)
    session.commit()

    unmatched_cnt, unfixed_cnt = _collab_summary_for_photo(
        photo, viewer_enabled=True
    )
    rem_sec = max(1, int((lock.expires_at - now).total_seconds()))
    return jsonify(
        {
            "ok": True,
            "remaining_seconds": rem_sec,
            "labels": _visible_photo_labels_for_member(
                photo, viewer_enabled=True, opted_out_ids=opted_out_ids
            ),
            "collab_faces": _serialize_collab_faces(
                photo, viewer_id=viewer.id, opted_out_ids=opted_out_ids
            ),
            "unmatchedCount": unmatched_cnt,
            "unfixedCount": unfixed_cnt,
        }
    )


@bp.route("/photos/<tag_name>/collab/release.json", methods=["POST"])
@login_required
def photo_collab_release_json(tag_name: str):
    viewer = get_current_member()
    assert viewer is not None
    session = get_db()
    payload = request.get_json(silent=True) or {}
    photo_name = str(payload.get("photo_name") or "").strip()
    tag = _get_photo_album_tag_or_404(session, tag_name)
    photo = session.scalar(
        select(Photo).where(Photo.tag_id == tag.id, Photo.name == photo_name)
    )
    if photo is not None:
        release_photo_lock(session, photo.id, viewer.id)
        session.commit()
    return jsonify({"ok": True})


@bp.route("/photos/<tag_name>/tiles/<photo_hash>/<int:z>/<int:x>_<int:y>.jpg")
@login_required
def photo_tile(tag_name: str, photo_hash: str, z: int, x: int, y: int):
    if not is_safe_path_component(photo_hash):
        abort(404)
    inst_name = str(current_app.config["INSTANCE_NAME"])
    cache_key = (inst_name, tag_name, photo_hash)
    verified_keys: set[tuple[str, str, str]] = current_app.extensions.setdefault(
        "verified_photo_tile_keys", set()
    )
    if cache_key not in verified_keys:
        session = get_db()
        photo_id = session.scalar(
            select(Photo.id)
            .join(Tag, Photo.tag_id == Tag.id)
            .join(Instance, Tag.instance_id == Instance.id)
            .where(
                Instance.name == inst_name,
                Tag.name == tag_name,
                Photo.hash == photo_hash,
            )
        )
        if photo_id is None:
            abort(404)
        if len(verified_keys) >= 8192:
            verified_keys.clear()
        verified_keys.add(cache_key)

    tile_file = (
        Path(current_app.config["TILE_PATH"])
        / photo_hash
        / str(z)
        / f"{x}_{y}.jpg"
    )
    if not tile_file.is_file():
        abort(404)

    return send_file(
        tile_file,
        mimetype="image/jpeg",
        conditional=True,
        etag=f"tile-{photo_hash}-{z}-{x}-{y}",
        max_age=31536000,
    )


@bp.route("/photos/<tag_name>/<photo_name>")
@login_required
def photo_file(tag_name: str, photo_name: str):
    if not is_safe_path_component(photo_name):
        abort(404)
    session = get_db()
    photo = session.scalar(
        select(Photo)
        .join(Tag, Photo.tag_id == Tag.id)
        .join(Instance, Tag.instance_id == Instance.id)
        .options(selectinload(Photo.tag))
        .where(
            Instance.name == current_app.config["INSTANCE_NAME"],
            Tag.name == tag_name,
            Photo.name == photo_name,
        )
    )
    if photo is None:
        abort(404)

    variant = request.args.get("type", "")
    if variant == "thumb":
        tile0 = (
            Path(current_app.config["TILE_PATH"])
            / photo.hash
            / "0"
            / "0_0.jpg"
        )
        if tile0.is_file():
            return send_file(
                tile0,
                mimetype="image/jpeg",
                conditional=True,
                etag=f"tile0-{photo.hash}",
                max_age=86400,
            )
        target = Path(current_app.config["THUMB_PATH"]) / f"{photo.hash}.jpg"
        if not target.is_file():
            abort(404)
        return send_file(
            target,
            mimetype="image/jpeg",
            conditional=True,
            etag=f"thumb-{photo.hash}",
            max_age=86400,
        )

    if variant == "mid":
        target = Path(current_app.config["MID_PATH"]) / f"{photo.hash}.jpg"
        if not target.is_file():
            abort(404)
        return send_file(
            target,
            mimetype="image/jpeg",
            conditional=True,
            etag=f"mid-{photo.hash}",
            max_age=86400,
        )

    if variant != "":
        abort(404)

    raw_photopath = (photo.tag.photopath or "").strip()
    if not raw_photopath:
        abort(404)
    orig_file = Path(raw_photopath) / photo.name
    if not orig_file.is_file():
        abort(404)

    mime = (
        "image/png"
        if orig_file.suffix.lower() == ".png"
        else "image/jpeg"
    )
    as_attachment = request.args.get("download") == "1"
    return send_file(
        orig_file,
        mimetype=mime,
        as_attachment=as_attachment,
        download_name=photo.name if as_attachment else None,
        conditional=True,
        etag=f"orig-{photo.hash}",
    )
