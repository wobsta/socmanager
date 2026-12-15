"""Who-is-Who spatial-temporal member matching, avatar pre-computation, and 5-minute photo locks."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
import datetime
import hashlib
import io
import math
from pathlib import Path
import re

import click
from flask import Flask, current_app, has_app_context
from PIL import Image, ImageOps
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from ..db import get_engine
from ..models import (
    Instance,
    Member,
    MemberWhoiswho,
    Photo,
    PhotoEditLock,
    PhotoFace,
    PhotoFaceExclusion,
    RecordingFile,
    Tag,
    member_tag_table,
)
from .faces import (
    _open_photo_rgb_matching_db,
    cosine_similarity,
    ensure_missing_face_embeddings,
    unpack_embedding,
)
from .photos import compute_max_zoom, has_tile_pyramid
from .recordings import is_safe_path_component

VOICE_NAMES: tuple[str, ...] = ("Sopran", "Alt", "Tenor", "Bass")
AVATAR_SIZE = 256
PHOTO_LOCK_MINUTES = 5
TEMPORAL_TAU_YEARS = 6.0
MIN_CHOIR_AGE_YEARS = 12.0
MIN_MATCH_SCORE = 0.45
HIGH_CONF_ANCHOR_SCORE = 0.62

FOLDER_YYYYMMDD_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:_|$)")
DESC_SEASON_YEAR_RE = re.compile(
    r"\((?:[^)]*?\b)?(Frühjahr|Sommer|August|Herbst|Winter)\s+(20\d{2})\b",
    re.IGNORECASE,
)

PLACEHOLDER_AVATAR_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" role="img" aria-label="Platzhalter">'
    '<rect width="128" height="128" fill="#e9eef6"/>'
    '<circle cx="64" cy="48" r="23" fill="#9fb0cc"/>'
    '<path d="M22 118c4-24 21-38 42-38s38 14 42 38z" fill="#9fb0cc"/>'
    "</svg>"
).encode("utf-8")


def is_whoiswho_enabled(pref: MemberWhoiswho | None) -> bool:
    """Return True if member participates in Who-is-Who (default ON when no row exists)."""
    return True if pref is None else bool(pref.enabled)


def load_opted_out_member_ids(session: Session, instance_id: int) -> set[int]:
    """Return IDs of members in instance_id who switched Who-is-Who OFF."""
    return set(
        session.scalars(
            select(MemberWhoiswho.member_id)
            .join(Member, MemberWhoiswho.member_id == Member.id)
            .where(
                Member.instance_id == instance_id,
                MemberWhoiswho.enabled.is_(False),
            )
        ).all()
    )


def load_tag_participants(
    session: Session,
    tag_id: int,
    *,
    instance_id: int,
    exclude_member_ids: set[int] | None = None,
) -> list[dict]:
    """Load sorted project participants with voice group without hydrating full Member.tags ORM collections."""
    member_rows = session.execute(
        select(Member.id, Member.firstname, Member.lastname)
        .join(member_tag_table, member_tag_table.c.member_id == Member.id)
        .where(member_tag_table.c.tag_id == tag_id)
        .order_by(Member.lastname, Member.firstname, Member.id)
    ).all()
    if exclude_member_ids:
        member_rows = [
            row for row in member_rows if int(row.id) not in exclude_member_ids
        ]
    if not member_rows:
        return []

    m_ids = [int(row.id) for row in member_rows]
    voice_tags_by_mid: dict[int, set[str]] = defaultdict(set)
    for mid, vname in session.execute(
        select(member_tag_table.c.member_id, Tag.name)
        .join(Tag, Tag.id == member_tag_table.c.tag_id)
        .where(
            Tag.instance_id == instance_id,
            Tag.name.in_(VOICE_NAMES),
            member_tag_table.c.member_id.in_(m_ids),
        )
    ).all():
        voice_tags_by_mid[int(mid)].add(str(vname))

    participants: list[dict] = []
    for row in member_rows:
        mid = int(row.id)
        vset = voice_tags_by_mid.get(mid, ())
        voice = next((v for v in VOICE_NAMES if v in vset), "")
        participants.append(
            {
                "id": mid,
                "name": f"{row.firstname} {row.lastname}",
                "voice": voice,
            }
        )
    return participants


def _parse_date_from_tag_fallback(tag: Tag) -> datetime.date | None:
    for raw_path in ((tag.recording or "").strip(), (tag.photopath or "").strip()):
        if not raw_path:
            continue
        base = Path(raw_path).name
        m = FOLDER_YYYYMMDD_RE.match(base)
        if m:
            try:
                return datetime.date(
                    int(m.group(1)), int(m.group(2)), int(m.group(3))
                )
            except ValueError:
                pass

    desc_text = (tag.description or "").strip()
    sm = DESC_SEASON_YEAR_RE.search(desc_text)
    if sm:
        season = sm.group(1).lower()
        year = int(sm.group(2))
        month_day = {
            "frühjahr": (5, 1),
            "sommer": (7, 15),
            "august": (8, 8),
            "herbst": (11, 15),
            "winter": (12, 15),
        }.get(season, (6, 15))
        return datetime.date(year, month_day[0], month_day[1])
    return None


def load_instance_tag_dates(
    session: Session,
    instance_id: int,
    *,
    recording_root: Path | None = None,
) -> dict[int, datetime.date]:
    """Resolve concert dates for all tags of an instance via their first .flac file (with fallback)."""
    tags = session.scalars(select(Tag).where(Tag.instance_id == instance_id)).all()
    if not tags:
        return {}

    flac_rows = session.execute(
        select(
            RecordingFile.tag_id,
            RecordingFile.filename,
            RecordingFile.timestamp,
        )
        .join(Tag, RecordingFile.tag_id == Tag.id)
        .where(
            Tag.instance_id == instance_id,
            RecordingFile.filename.like("%.flac"),
        )
        .order_by(RecordingFile.tag_id, RecordingFile.filename)
    ).all()

    dates: dict[int, datetime.date] = {}
    for row in flac_rows:
        if row.tag_id not in dates and row.timestamp is not None:
            dates[row.tag_id] = row.timestamp.date()

    for t in tags:
        if t.id in dates:
            continue
        slug = (t.recording or "").strip()
        if recording_root is not None and slug and is_safe_path_component(slug):
            flac_dir = recording_root / "flac" / slug
            if flac_dir.is_dir():
                for entry in sorted(flac_dir.iterdir()):
                    if (
                        not entry.name.startswith(".")
                        and entry.is_file()
                        and entry.suffix.lower() == ".flac"
                    ):
                        dates[t.id] = datetime.date.fromtimestamp(
                            entry.stat().st_mtime
                        )
                        break
        if t.id not in dates:
            fb = _parse_date_from_tag_fallback(t)
            if fb is not None:
                dates[t.id] = fb

    return dates


def _square_portrait_crop_bounds(
    img_w: int,
    img_h: int,
    left: int,
    top: int,
    width: int,
    height: int,
    *,
    expand: float = 1.55,
) -> tuple[int, int, int, int]:
    """Compute clamped square portrait crop bounds (x0, y0, x1, y1) around a face box."""
    cx = left + width * 0.5
    cy = top + height * 0.48
    max_side = max(8, min(img_w, img_h))
    side = max(16, min(max_side, int(round(max(width, height) * expand))))
    x0 = int(round(cx - side * 0.5))
    y0 = int(round(cy - side * 0.5))
    if x0 < 0:
        x0 = 0
    if y0 < 0:
        y0 = 0
    if x0 + side > img_w:
        x0 = max(0, img_w - side)
    if y0 + side > img_h:
        y0 = max(0, img_h - side)
    return (x0, y0, min(img_w, x0 + side), min(img_h, y0 + side))


def _crop_region_from_max_zoom_tiles(
    photo: Photo,
    bounds: tuple[int, int, int, int],
    *,
    tile_root: Path,
    tile_size: int = 256,
) -> Image.Image | None:
    """Fast sub-region stitch from 1:1 max-zoom tiles without decoding the full multi-megapixel JPEG."""
    if not has_tile_pyramid(tile_root, photo.hash):
        return None
    x0, y0, x1, y1 = bounds
    if x1 <= x0 or y1 <= y0:
        return None
    max_z = compute_max_zoom(photo.width, photo.height, tile_size)
    z_dir = tile_root / photo.hash / str(max_z)
    if not z_dir.is_dir():
        return None

    tx_min = max(0, x0 // tile_size)
    ty_min = max(0, y0 // tile_size)
    tx_max = (x1 - 1) // tile_size
    ty_max = (y1 - 1) // tile_size

    canvas = Image.new("RGB", (x1 - x0, y1 - y0), (233, 238, 246))
    for ty in range(ty_min, ty_max + 1):
        for tx in range(tx_min, tx_max + 1):
            tpath = z_dir / f"{tx}_{ty}.jpg"
            if not tpath.is_file():
                canvas.close()
                return None
            tile_x0 = tx * tile_size
            tile_y0 = ty * tile_size
            with Image.open(tpath) as tim:
                rgb_tile = tim.convert("RGB") if tim.mode != "RGB" else tim.copy()
            ix0 = max(x0, tile_x0)
            iy0 = max(y0, tile_y0)
            ix1 = min(x1, tile_x0 + rgb_tile.width)
            iy1 = min(y1, tile_y0 + rgb_tile.height)
            if ix1 > ix0 and iy1 > iy0:
                sub = rgb_tile.crop((ix0 - tile_x0, iy0 - tile_y0, ix1 - tile_x0, iy1 - tile_y0))
                canvas.paste(sub, (ix0 - x0, iy0 - y0))
                sub.close()
            rgb_tile.close()
    return canvas


def render_face_crop_jpeg(
    photo: Photo,
    face: PhotoFace,
    *,
    tile_root: Path | None = None,
    tile_size: int = 256,
    out_size: int = AVATAR_SIZE,
) -> bytes | None:
    """Render a square JPEG portrait crop for face (preferring fast 1:1 tiles, falling back to source file)."""
    bounds = _square_portrait_crop_bounds(
        photo.width,
        photo.height,
        face.left,
        face.top,
        face.width,
        face.height,
    )
    cropped: Image.Image | None = None
    if tile_root is not None:
        cropped = _crop_region_from_max_zoom_tiles(
            photo, bounds, tile_root=tile_root, tile_size=tile_size
        )

    if cropped is None:
        raw_photopath = (photo.tag.photopath or "").strip() if photo.tag else ""
        src_path = Path(raw_photopath) / photo.name if raw_photopath else None
        if src_path is not None and src_path.is_file():
            rgb = _open_photo_rgb_matching_db(photo, src_path)
            try:
                cropped = rgb.crop(bounds)
            finally:
                rgb.close()

    if cropped is None:
        return None

    try:
        resized = ImageOps.fit(
            cropped,
            (out_size, out_size),
            method=Image.Resampling.LANCZOS,
        )
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=86, optimize=True)
        resized.close()
        return buf.getvalue()
    finally:
        cropped.close()


def encode_custom_upload_avatar_jpeg(
    raw_bytes: bytes,
    *,
    out_size: int = AVATAR_SIZE,
) -> tuple[bytes, str]:
    """Validate and center-crop a user-uploaded image into a stripped 256x256 display-only JPEG (no vector!)."""
    if not raw_bytes or len(raw_bytes) > 15 * 1024 * 1024:
        raise ValueError("Bitte eine Bilddatei bis maximal 15 MB auswählen.")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            transposed = ImageOps.exif_transpose(im)
            if transposed.width < 32 or transposed.height < 32:
                raise ValueError("Das Bild ist zu klein (mindestens 32×32 Pixel).")
            rgb = transposed.convert("RGB")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Ungültige oder nicht unterstützte Bilddatei.") from exc

    try:
        fitted = ImageOps.fit(
            rgb,
            (out_size, out_size),
            method=Image.Resampling.LANCZOS,
        )
        buf = io.BytesIO()
        fitted.save(buf, format="JPEG", quality=86, optimize=True)
        fitted.close()
        jpeg_bytes = buf.getvalue()
        return jpeg_bytes, hashlib.sha256(jpeg_bytes).hexdigest()
    finally:
        rgb.close()


def _resolve_tile_config() -> tuple[Path | None, int]:
    if has_app_context():
        tp = current_app.config.get("TILE_PATH")
        ts = int(current_app.config.get("TILE_SIZE", 256))
        return (Path(tp) if tp else None, ts)
    return (None, 256)


def refresh_member_avatar(
    session: Session,
    member_id: int,
    *,
    tag_dates: dict[int, datetime.date] | None = None,
    tile_root: Path | None = None,
    tile_size: int = 256,
    force: bool = False,
) -> None:
    """Recompute or clean up the pre-computed 256x256 avatar for member_id (never touches 'upload' avatars)."""
    if tile_root is None:
        tile_root, tile_size = _resolve_tile_config()

    pref = session.get(MemberWhoiswho, member_id)
    if pref is not None and pref.avatar_source == "upload" and pref.avatar_jpeg:
        return

    faces = session.scalars(
        select(PhotoFace)
        .join(Photo, PhotoFace.photo_id == Photo.id)
        .options(selectinload(PhotoFace.photo).selectinload(Photo.tag))
        .where(
            PhotoFace.member_id == member_id,
            PhotoFace.discarded.is_(False),
        )
    ).all()

    now = datetime.datetime.now()
    if pref is not None and pref.avatar_source == "face" and pref.avatar_face_id is not None:
        chosen = next((f for f in faces if f.id == pref.avatar_face_id), None)
        if chosen is not None:
            if pref.avatar_jpeg is not None and not force:
                return
            jpeg = render_face_crop_jpeg(
                chosen.photo, chosen, tile_root=tile_root, tile_size=tile_size
            )
            if jpeg is not None:
                pref.avatar_jpeg = jpeg
                pref.avatar_sha256 = hashlib.sha256(jpeg).hexdigest()
                pref.updated_at = now
                return
        # Chosen face no longer assigned to this member -> revert to auto
        pref.avatar_source = "auto"
        pref.avatar_face_id = None
        pref.avatar_jpeg = None
        pref.avatar_sha256 = None

    if not faces:
        if pref is not None:
            pref.avatar_face_id = None
            pref.avatar_jpeg = None
            pref.avatar_sha256 = None
            pref.updated_at = now
        return

    if tag_dates is None:
        inst_id = faces[0].photo.tag.instance_id
        rec_root = (
            Path(current_app.config["RECORDING_PATH"])
            if has_app_context() and current_app.config.get("RECORDING_PATH")
            else None
        )
        tag_dates = load_instance_tag_dates(
            session, inst_id, recording_root=rec_root
        )

    def _face_rank(f: PhotoFace) -> tuple[int, int, int, float]:
        if f.confirmed_by_id == member_id:
            tier = 2
        elif f.confirmed_by_id is not None:
            tier = 1
        else:
            tier = 0
        t_date = tag_dates.get(f.photo.tag_id) if tag_dates else None
        ord_day = t_date.toordinal() if t_date is not None else 0
        res_bucket = 1 if min(f.width, f.height) >= 44 else 0
        qual = float(f.match_score or f.det_score or 0.5) + min(120, min(f.width, f.height)) * 0.002
        return (tier, ord_day, res_bucket, qual)

    best_face = max(faces, key=_face_rank)
    if (
        pref is not None
        and pref.avatar_source == "auto"
        and pref.avatar_face_id == best_face.id
        and pref.avatar_jpeg is not None
        and not force
    ):
        return

    jpeg = render_face_crop_jpeg(
        best_face.photo, best_face, tile_root=tile_root, tile_size=tile_size
    )
    if jpeg is None:
        return

    if pref is None:
        pref = MemberWhoiswho(
            member_id=member_id,
            enabled=True,
            avatar_source="auto",
        )
        session.add(pref)

    pref.avatar_source = "auto"
    pref.avatar_face_id = best_face.id
    pref.avatar_jpeg = jpeg
    pref.avatar_sha256 = hashlib.sha256(jpeg).hexdigest()
    pref.updated_at = now


def refresh_avatars_for_members(
    session: Session,
    member_ids: Iterable[int],
    *,
    tag_dates: dict[int, datetime.date] | None = None,
) -> None:
    tile_root, tile_size = _resolve_tile_config()
    for m_id in sorted({int(x) for x in member_ids if x is not None}):
        refresh_member_avatar(
            session,
            m_id,
            tag_dates=tag_dates,
            tile_root=tile_root,
            tile_size=tile_size,
        )


def _face_center_and_size(face: PhotoFace) -> tuple[float, float, float]:
    cx = float(face.left) + float(face.width) * 0.5
    cy = float(face.top) + float(face.height) * 0.5
    sz = math.sqrt(max(16.0, float(face.width) * float(face.height)))
    return cx, cy, sz


def _median_face_scale(faces: Sequence[PhotoFace]) -> float:
    sizes = sorted(
        math.sqrt(max(16.0, float(f.width) * float(f.height)))
        for f in faces
        if not f.discarded
    )
    if not sizes:
        return 48.0
    return sizes[len(sizes) // 2]


def _build_temporal_reference_index(
    confirmed_faces: Sequence[PhotoFace],
    *,
    target_date: datetime.date | None,
    tag_dates: dict[int, datetime.date],
    opted_out_ids: set[int],
    tau_years: float = TEMPORAL_TAU_YEARS,
) -> dict[
    int,
    tuple[
        tuple[float, ...],
        list[tuple[tuple[float, ...], datetime.date | None]],
    ],
]:
    by_member: dict[int, list[tuple[tuple[float, ...], datetime.date | None]]] = (
        defaultdict(list)
    )
    for f in confirmed_faces:
        if (
            f.member_id is None
            or f.confirmed_by_id is None
            or f.discarded
            or f.embedding is None
            or f.member_id in opted_out_ids
        ):
            continue
        try:
            vec = unpack_embedding(f.embedding)
        except ValueError:
            continue
        ref_date = tag_dates.get(f.photo.tag_id) if f.photo is not None else None
        by_member[f.member_id].append((vec, ref_date))

    index: dict[
        int,
        tuple[
            tuple[float, ...],
            list[tuple[tuple[float, ...], datetime.date | None]],
        ],
    ] = {}
    for m_id, items in by_member.items():
        dim = len(items[0][0])
        same_dim = [(v, d) for v, d in items if len(v) == dim]
        if not same_dim:
            continue
        sums = [0.0] * dim
        for v, ref_date in same_dim:
            if target_date is not None and ref_date is not None:
                dt_years = abs((target_date - ref_date).days) / 365.25
                w = max(0.04, math.exp(-dt_years / max(0.5, tau_years)))
            elif target_date is not None:
                w = 0.5
            else:
                w = 1.0
            for i, val in enumerate(v):
                sums[i] += w * val
        norm_sq = sum(s * s for s in sums)
        if norm_sq <= 1e-12:
            proto = same_dim[0][0]
        else:
            inv = 1.0 / math.sqrt(norm_sq)
            proto = tuple(s * inv for s in sums)
        index[m_id] = (proto, same_dim)
    return index


def _visual_similarity(
    q_vec: Sequence[float],
    ref_entry: tuple[
        tuple[float, ...],
        Sequence[tuple[tuple[float, ...], datetime.date | None]],
    ],
    target_date: datetime.date | None,
) -> float:
    proto, exemplars = ref_entry
    if len(proto) != len(q_vec):
        return -1.0
    best_ex = -1.0
    for ex_vec, ex_date in exemplars:
        raw = cosine_similarity(q_vec, ex_vec)
        if target_date is not None and ex_date is not None:
            dt_years = abs((target_date - ex_date).days) / 365.25
            adj = raw - min(0.06, 0.003 * dt_years)
        else:
            adj = raw
        if adj > best_ex:
            best_ex = adj
    return 0.65 * best_ex + 0.35 * cosine_similarity(q_vec, proto)


def _predict_stage_positions_for_photo(
    target_photo_id: int,
    target_scale: float,
    anchors_by_photo: dict[int, dict[int, tuple[float, float]]],
    scales_by_photo: dict[int, float],
) -> dict[int, tuple[float, float]]:
    """Predict expected (cx, cy) on target_photo_id for members seen on sibling photos of the same project."""
    target_anchors = anchors_by_photo.get(target_photo_id, {})
    if not target_anchors:
        return {}

    predictions_acc: dict[int, list[tuple[float, float, float]]] = defaultdict(list)
    for sib_photo_id, sib_anchors in anchors_by_photo.items():
        if sib_photo_id == target_photo_id or not sib_anchors:
            continue
        shared_mids = [m for m in sib_anchors if m in target_anchors]
        if not shared_mids:
            continue
        sib_scale = max(8.0, scales_by_photo.get(sib_photo_id, target_scale))
        scale_ratio = target_scale / sib_scale

        # If >= 2 shared anchors exist with non-zero spread, estimate empirical scale ratio too
        if len(shared_mids) >= 2:
            ratios: list[float] = []
            for i in range(min(6, len(shared_mids))):
                for j in range(i + 1, min(6, len(shared_mids))):
                    m1, m2 = shared_mids[i], shared_mids[j]
                    ds = math.hypot(
                        sib_anchors[m1][0] - sib_anchors[m2][0],
                        sib_anchors[m1][1] - sib_anchors[m2][1],
                    )
                    dt = math.hypot(
                        target_anchors[m1][0] - target_anchors[m2][0],
                        target_anchors[m1][1] - target_anchors[m2][1],
                    )
                    if ds >= sib_scale * 0.6 and dt >= target_scale * 0.4:
                        ratios.append(dt / ds)
            if ratios:
                ratios.sort()
                scale_ratio = ratios[len(ratios) // 2]

        for cand_mid, (scx, scy) in sib_anchors.items():
            if cand_mid in target_anchors:
                continue
            # Use up to 3 nearest shared anchors on sibling photo for local stage offset prediction
            ranked_shared = sorted(
                shared_mids,
                key=lambda am: math.hypot(
                    scx - sib_anchors[am][0], scy - sib_anchors[am][1]
                ),
            )[:3]
            for am in ranked_shared:
                asx, asy = sib_anchors[am]
                atx, aty = target_anchors[am]
                dist_norm = math.hypot(scx - asx, scy - asy) / sib_scale
                weight = 1.0 / (1.0 + 0.25 * dist_norm)
                px = atx + (scx - asx) * scale_ratio
                py = aty + (scy - asy) * scale_ratio
                predictions_acc[cand_mid].append((px, py, weight))

    predicted: dict[int, tuple[float, float]] = {}
    for m_id, triples in predictions_acc.items():
        w_sum = sum(w for _, _, w in triples)
        if w_sum > 0:
            predicted[m_id] = (
                sum(px * w for px, _, w in triples) / w_sum,
                sum(py * w for _, py, w in triples) / w_sum,
            )
    return predicted


def match_tag_photos(
    session: Session,
    tag: Tag,
    *,
    confirmed_faces: Sequence[PhotoFace] | None = None,
    tag_dates: dict[int, datetime.date] | None = None,
    opted_out_ids: set[int] | None = None,
    min_score: float = MIN_MATCH_SCORE,
    refresh_avatars: bool = True,
) -> dict[str, int]:
    """Match unassigned/unfixed faces across all photos of tag using temporal prototypes + stage formation."""
    inst_id = tag.instance_id
    if opted_out_ids is None:
        opted_out_ids = load_opted_out_member_ids(session, inst_id)
    if tag_dates is None:
        rec_root = (
            Path(current_app.config["RECORDING_PATH"])
            if has_app_context() and current_app.config.get("RECORDING_PATH")
            else None
        )
        tag_dates = load_instance_tag_dates(
            session, inst_id, recording_root=rec_root
        )
    if confirmed_faces is None:
        confirmed_faces = session.scalars(
            select(PhotoFace)
            .join(Photo, PhotoFace.photo_id == Photo.id)
            .join(Tag, Photo.tag_id == Tag.id)
            .options(selectinload(PhotoFace.photo))
            .where(
                Tag.instance_id == inst_id,
                PhotoFace.confirmed_by_id.is_not(None),
                PhotoFace.member_id.is_not(None),
                PhotoFace.discarded.is_(False),
                PhotoFace.embedding.is_not(None),
            )
        ).all()

    photos = session.scalars(
        select(Photo)
        .options(
            selectinload(Photo.faces).selectinload(PhotoFace.exclusions),
            selectinload(Photo.tag),
        )
        .where(Photo.tag_id == tag.id)
        .order_by(Photo.name)
    ).all()
    if not photos:
        return {"photos": 0, "auto_matched": 0, "confirmed_kept": 0}

    # Strictly restrict candidates to member_tag participants of this project tag!
    participants = session.scalars(
        select(Member)
        .join(member_tag_table, member_tag_table.c.member_id == Member.id)
        .options(selectinload(Member.tags))
        .where(member_tag_table.c.tag_id == tag.id)
    ).all()

    target_date = tag_dates.get(tag.id)
    min_age_days = int(round(MIN_CHOIR_AGE_YEARS * 365.25))
    eligible_members: dict[int, Member] = {}
    member_voices: dict[int, str | None] = {}
    for m in participants:
        if m.id in opted_out_ids:
            continue
        if (
            target_date is not None
            and m.birthday is not None
            and (target_date - m.birthday).days < min_age_days
        ):
            continue
        eligible_members[m.id] = m
        member_voices[m.id] = m.voice_name

    ref_index = _build_temporal_reference_index(
        confirmed_faces,
        target_date=target_date,
        tag_dates=tag_dates,
        opted_out_ids=opted_out_ids,
    )

    touched_members: set[int] = set()
    confirmed_kept = 0

    # Precompute visual similarity matrices & Pass-1 high-confidence anchors across the project album
    scales_by_photo: dict[int, float] = {}
    anchors_by_photo: dict[int, dict[int, tuple[float, float]]] = defaultdict(dict)
    vis_scores_by_face: dict[int, dict[int, float]] = {}

    for p in photos:
        scales_by_photo[p.id] = _median_face_scale(p.faces)
        locked_on_photo: set[int] = set()
        for f in p.faces:
            if f.discarded:
                if f.member_id is not None or f.confirmed_by_id is not None:
                    touched_members.add(f.member_id)  # type: ignore[arg-type]
                    f.member_id = None
                    f.confirmed_by_id = None
                    f.match_score = None
                continue
            if f.confirmed_by_id is not None and f.member_id is not None:
                confirmed_kept += 1
                locked_on_photo.add(f.member_id)
                if f.member_id not in opted_out_ids:
                    cx, cy, _ = _face_center_and_size(f)
                    anchors_by_photo[p.id][f.member_id] = (cx, cy)
                continue

            # Unfixed box: remember previous auto-match so its avatar refreshes if cleared/changed
            if f.member_id is not None:
                touched_members.add(f.member_id)
                f.member_id = None
                f.match_score = None

            if f.embedding is None:
                continue
            try:
                q_vec = unpack_embedding(f.embedding)
            except ValueError:
                continue

            excluded_mids = {ex.member_id for ex in f.exclusions}
            f_scores: dict[int, float] = {}
            for m_id in eligible_members:
                if m_id in locked_on_photo or m_id in excluded_mids:
                    continue
                ref_entry = ref_index.get(m_id)
                if ref_entry is None:
                    continue
                sim = _visual_similarity(q_vec, ref_entry, target_date)
                if sim > 0.20:
                    f_scores[m_id] = sim
            vis_scores_by_face[f.id] = f_scores

        # Add unambiguous visual hits on photo p as Pass-1 album stage anchors
        used_pass1: set[int] = set(locked_on_photo)
        pass1_cands: list[tuple[float, PhotoFace, int]] = []
        for f in p.faces:
            f_scores = vis_scores_by_face.get(f.id)
            if not f_scores:
                continue
            ranked = sorted(f_scores.items(), key=lambda kv: kv[1], reverse=True)
            best_mid, best_sc = ranked[0]
            second_sc = ranked[1][1] if len(ranked) > 1 else -1.0
            if best_sc >= HIGH_CONF_ANCHOR_SCORE and (best_sc - second_sc) >= 0.06:
                pass1_cands.append((best_sc, f, best_mid))
        for _, f, best_mid in sorted(pass1_cands, key=lambda t: t[0], reverse=True):
            if best_mid not in used_pass1:
                used_pass1.add(best_mid)
                cx, cy, _ = _face_center_and_size(f)
                anchors_by_photo[p.id][best_mid] = (cx, cy)

    # Pass 2: Combine visual similarity + cross-photo stage-position prediction + voice-group neighborhood
    auto_matched = 0
    for p in photos:
        p_scale = scales_by_photo[p.id]
        predicted_pos = _predict_stage_positions_for_photo(
            p.id, p_scale, anchors_by_photo, scales_by_photo
        )

        # Known voice-group anchor points on this photo (confirmed + Pass-1 anchors)
        voice_points: list[tuple[float, float, str]] = []
        for am_id, (acx, acy) in anchors_by_photo.get(p.id, {}).items():
            v_name = member_voices.get(am_id)
            if v_name:
                voice_points.append((acx, acy, v_name))

        locked_mids: set[int] = {
            f.member_id
            for f in p.faces
            if not f.discarded
            and f.confirmed_by_id is not None
            and f.member_id is not None
        }
        editable_faces = [
            f
            for f in p.faces
            if not f.discarded
            and f.confirmed_by_id is None
            and f.id in vis_scores_by_face
        ]

        scored_triples: list[tuple[float, int, int]] = []
        face_by_id = {f.id: f for f in editable_faces}
        for f in editable_faces:
            fcx, fcy, _ = _face_center_and_size(f)
            f_scores = vis_scores_by_face[f.id]

            # Local voice-group majority among up to 6 nearest anchors within 4.8 * p_scale
            nearby_voices = [
                v_name
                for vx, vy, v_name in sorted(
                    voice_points,
                    key=lambda vp: math.hypot(fcx - vp[0], fcy - vp[1]),
                )[:6]
                if 1.0 < math.hypot(fcx - vx, fcy - vy) <= 4.8 * p_scale
            ]
            dominant_voice: str | None = None
            if len(nearby_voices) >= 2:
                top_v, top_cnt = Counter(nearby_voices).most_common(1)[0]
                if top_cnt >= 2 and top_cnt >= len(nearby_voices) * 0.5:
                    dominant_voice = top_v

            for m_id, base_sim in f_scores.items():
                if m_id in locked_mids:
                    continue
                total_sc = base_sim

                # Cross-photo stage formation bonus / penalty
                pred_xy = predicted_pos.get(m_id)
                if pred_xy is not None:
                    dist_units = math.hypot(fcx - pred_xy[0], fcy - pred_xy[1]) / max(
                        8.0, p_scale
                    )
                    if dist_units <= 2.6:
                        total_sc += 0.14 * math.exp(-((dist_units / 1.4) ** 2))
                    elif dist_units >= 6.0:
                        total_sc -= 0.12

                # Local voice-group block coherence bonus
                if dominant_voice is not None:
                    cand_voice = member_voices.get(m_id)
                    if cand_voice == dominant_voice:
                        total_sc += 0.04
                    elif cand_voice is not None and (
                        (dominant_voice in ("Sopran", "Alt"))
                        != (cand_voice in ("Sopran", "Alt"))
                    ):
                        total_sc -= 0.05

                if total_sc >= min_score:
                    scored_triples.append((total_sc, f.id, m_id))

        scored_triples.sort(key=lambda t: t[0], reverse=True)
        used_faces: set[int] = set()
        used_members: set[int] = set(locked_mids)
        for sc, f_id, m_id in scored_triples:
            if f_id in used_faces or m_id in used_members:
                continue
            f_obj = face_by_id[f_id]
            f_obj.member_id = m_id
            f_obj.match_score = round(min(1.0, float(sc)), 4)
            used_faces.add(f_id)
            used_members.add(m_id)
            touched_members.add(m_id)
            auto_matched += 1

    session.flush()
    if refresh_avatars and touched_members:
        refresh_avatars_for_members(session, touched_members, tag_dates=tag_dates)
        session.flush()

    return {
        "photos": len(photos),
        "auto_matched": auto_matched,
        "confirmed_kept": confirmed_kept,
    }


def match_instance_photos(
    session: Session,
    instance_id: int,
    *,
    tag_name: str | None = None,
    min_score: float = MIN_MATCH_SCORE,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Ensure any missing 512-D embeddings exist, then run Who-is-Who automatic matching across one or all photo tags."""
    embedded_count = ensure_missing_face_embeddings(
        session,
        instance_id,
        tag_name=tag_name,
        progress_cb=progress_cb,
    )
    opted_out_ids = load_opted_out_member_ids(session, instance_id)
    rec_root = (
        Path(current_app.config["RECORDING_PATH"])
        if has_app_context() and current_app.config.get("RECORDING_PATH")
        else None
    )
    tag_dates = load_instance_tag_dates(
        session, instance_id, recording_root=rec_root
    )
    confirmed_faces = session.scalars(
        select(PhotoFace)
        .join(Photo, PhotoFace.photo_id == Photo.id)
        .join(Tag, Photo.tag_id == Tag.id)
        .options(selectinload(PhotoFace.photo))
        .where(
            Tag.instance_id == instance_id,
            PhotoFace.confirmed_by_id.is_not(None),
            PhotoFace.member_id.is_not(None),
            PhotoFace.discarded.is_(False),
            PhotoFace.embedding.is_not(None),
        )
    ).all()

    stmt = (
        select(Tag)
        .where(
            Tag.instance_id == instance_id,
            Tag.id.in_(select(Photo.tag_id).distinct()),
        )
        .order_by(Tag.id)
    )
    if tag_name:
        stmt = stmt.where(Tag.name == tag_name)
    tags = session.scalars(stmt).all()

    totals = {
        "tags": 0,
        "photos": 0,
        "embedded": embedded_count,
        "auto_matched": 0,
        "confirmed_kept": 0,
    }
    for t in tags:
        res = match_tag_photos(
            session,
            t,
            confirmed_faces=confirmed_faces,
            tag_dates=tag_dates,
            opted_out_ids=opted_out_ids,
            min_score=min_score,
            refresh_avatars=True,
        )
        totals["tags"] += 1
        totals["photos"] += res["photos"]
        totals["auto_matched"] += res["auto_matched"]
        totals["confirmed_kept"] += res["confirmed_kept"]
    return totals


def acquire_or_refresh_photo_lock(
    session: Session,
    photo_id: int,
    member_id: int,
    *,
    now: datetime.datetime | None = None,
    duration_minutes: int = PHOTO_LOCK_MINUTES,
) -> tuple[bool, PhotoEditLock]:
    """Acquire or extend a 5-minute exclusive collaborative edit lock on photo_id for member_id."""
    cur_now = now or datetime.datetime.now()
    expires = cur_now + datetime.timedelta(minutes=duration_minutes)
    lock = session.scalar(
        select(PhotoEditLock)
        .options(selectinload(PhotoEditLock.member))
        .where(PhotoEditLock.photo_id == photo_id)
    )
    if lock is not None and lock.expires_at > cur_now and lock.member_id != member_id:
        return (False, lock)

    if lock is None:
        lock = PhotoEditLock(
            photo_id=photo_id,
            member_id=member_id,
            expires_at=expires,
        )
        session.add(lock)
    else:
        lock.member_id = member_id
        lock.expires_at = expires
    session.flush()
    return (True, lock)


def release_photo_lock(
    session: Session,
    photo_id: int,
    member_id: int,
) -> None:
    """Release photo_id's edit lock if held by member_id (or already expired)."""
    now = datetime.datetime.now()
    lock = session.get(PhotoEditLock, photo_id)
    if lock is not None and (lock.member_id == member_id or lock.expires_at <= now):
        session.delete(lock)
        session.flush()


@click.command("match-whoiswho")
@click.option("--tag", "tag_name", default=None, help="Match only a single tag.")
@click.option(
    "--min-score",
    type=float,
    default=MIN_MATCH_SCORE,
    help="Minimum combined match score threshold (default 0.45).",
)
def match_whoiswho_command(tag_name: str | None, min_score: float) -> None:
    """Run temporal + stage-formation Who-is-Who matching and refresh member avatars."""
    app = current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(app)
    factory = app.extensions["sqlalchemy_session_factory"]
    instance_name = str(app.config["INSTANCE_NAME"])

    with factory() as session:
        inst = session.scalar(select(Instance).where(Instance.name == instance_name))
        if inst is None:
            click.echo(f"Instanz {instance_name} nicht gefunden.")
            return
        stats = match_instance_photos(
            session,
            inst.id,
            tag_name=tag_name,
            min_score=min_score,
            progress_cb=click.echo,
        )
        session.commit()

    click.echo(
        f"Who-is-Who-Matching abgeschlossen ({stats['tags']} Alben, {stats['photos']} Fotos, "
        f"{stats['embedded']} neue Vektoren): "
        f"{stats['auto_matched']} automatische Zuordnungen, "
        f"{stats['confirmed_kept']} bestätigte Zuordnungen beibehalten."
    )


def init_app(app: Flask) -> None:
    app.cli.add_command(match_whoiswho_command)
