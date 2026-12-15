"""High-resolution photo pyramid tiler, thumbnail generator, legacy label scaler, and CLI/streaming scanner."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import math
import os
from pathlib import Path
import shutil
import uuid

import click
from flask import Flask, current_app, has_app_context
from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..db import get_engine
from .. helpers.recordings import format_filesize, is_safe_path_component
from ..models import Instance, Photo, PhotoLabel, Tag

# Stitched choir panoramas can legitimately exceed Pillow's ~89 MP default limit.
MAX_PHOTO_PIXELS = 500_000_000
SUPPORTED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
MD5_CHUNK_SIZE = 1024 * 1024


def compute_max_zoom(width: int, height: int, tile_size: int = 256) -> int:
    """Return pyramid max zoom level z where z=max_zoom is 1:1 original pixels and z=0 fits in one tile."""
    max_dim = max(1, int(width), int(height))
    if max_dim <= tile_size:
        return 0
    return int(math.ceil(math.log2(max_dim / tile_size)))


def level_dimensions(
    width: int, height: int, z: int, max_zoom: int
) -> tuple[int, int]:
    """Return (level_width, level_height) in pixels at zoom level z (0 <= z <= max_zoom)."""
    scale = 1 << max(0, max_zoom - z)
    return (
        max(1, int(math.ceil(width / scale))),
        max(1, int(math.ceil(height / scale))),
    )


def level_grid_shape(
    width: int, height: int, z: int, max_zoom: int, tile_size: int = 256
) -> tuple[int, int]:
    """Return (cols, rows) tile count at zoom level z."""
    lw, lh = level_dimensions(width, height, z, max_zoom)
    return (
        max(1, int(math.ceil(lw / tile_size))),
        max(1, int(math.ceil(lh / tile_size))),
    )


def has_tile_pyramid(tile_root: Path, photo_hash: str) -> bool:
    """Return True if a completed tile pyramid exists on disk for photo_hash."""
    if not is_safe_path_component(photo_hash):
        return False
    return (tile_root / photo_hash / "0" / "0_0.jpg").is_file()


def compute_file_md5(path: Path) -> str:
    """Compute hex MD5 digest of a photo file (matching legacy photo.hash contract)."""
    digest = hashlib.md5()
    with path.open("rb") as f:
        while True:
            chunk = f.read(MD5_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def list_album_image_files(photopath: Path) -> list[str]:
    """Return sorted visible image filenames in photopath."""
    if not photopath.is_dir():
        return []
    names: list[str] = []
    for entry in sorted(os.listdir(photopath)):
        if entry.startswith(".") or not is_safe_path_component(entry):
            continue
        full = photopath / entry
        if (
            full.is_file()
            and full.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
        ):
            names.append(entry)
    return names


def _open_trusted_rgb_image(
    source_path: Path,
    *,
    preserve_untransposed_size: tuple[int, int] | None = None,
) -> Image.Image:
    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_PHOTO_PIXELS
    try:
        with Image.open(source_path) as raw_im:
            raw_size = raw_im.size
            transposed = ImageOps.exif_transpose(raw_im)
            if (
                preserve_untransposed_size is not None
                and raw_size == preserve_untransposed_size
                and transposed.size != preserve_untransposed_size
            ):
                chosen = raw_im
            else:
                chosen = transposed
            if chosen.mode != "RGB":
                return chosen.convert("RGB")
            return chosen.copy()
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max


def _save_jpeg_atomic(img: Image.Image, target_path: Path, *, quality: int) -> int:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".tmp_{target_path.name}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    try:
        img.save(tmp_path, "JPEG", quality=quality, optimize=True)
        size = tmp_path.stat().st_size
        os.replace(tmp_path, target_path)
        return size
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _read_existing_jpeg_metrics(path: Path) -> tuple[int, int, int] | None:
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        with Image.open(path) as im:
            w, h = im.size
        return w, h, size
    except OSError:
        return None


def build_photo_derivatives(
    source_path: Path,
    photo_hash: str,
    *,
    thumb_root: Path,
    mid_root: Path,
    tile_root: Path,
    thumb_max: int = 150,
    mid_max: int = 750,
    tile_size: int = 256,
    force_tiles: bool = False,
    preserve_untransposed_size: tuple[int, int] | None = None,
) -> dict[str, int | bool]:
    """Ensure thumb, legacy mid, and multi-resolution 256px tile pyramid exist for source_path."""
    rgb = _open_trusted_rgb_image(
        source_path,
        preserve_untransposed_size=preserve_untransposed_size,
    )
    try:
        width, height = rgb.size
        file_size = source_path.stat().st_size

        mid_path = mid_root / f"{photo_hash}.jpg"
        mid_metrics = None if force_tiles else _read_existing_jpeg_metrics(mid_path)
        if mid_metrics is None:
            mid_img = rgb.copy()
            mid_img.thumbnail((mid_max, mid_max), Image.Resampling.LANCZOS)
            mid_w, mid_h = mid_img.size
            mid_sz = _save_jpeg_atomic(mid_img, mid_path, quality=88)
            mid_img.close()
        else:
            mid_w, mid_h, mid_sz = mid_metrics

        thumb_path = thumb_root / f"{photo_hash}.jpg"
        thumb_metrics = (
            None if force_tiles else _read_existing_jpeg_metrics(thumb_path)
        )
        if thumb_metrics is None:
            thumb_img = rgb.copy()
            thumb_img.thumbnail((thumb_max, thumb_max), Image.Resampling.LANCZOS)
            thumb_w, thumb_h = thumb_img.size
            thumb_sz = _save_jpeg_atomic(thumb_img, thumb_path, quality=85)
            thumb_img.close()
        else:
            thumb_w, thumb_h, thumb_sz = thumb_metrics

        max_zoom = compute_max_zoom(width, height, tile_size)
        tiles_built = False
        tile_count = 0

        if force_tiles or not has_tile_pyramid(tile_root, photo_hash):
            tile_root.mkdir(parents=True, exist_ok=True)
            target_dir = tile_root / photo_hash
            tmp_dir = (
                tile_root
                / f".tmp_{photo_hash}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
            )
            tmp_dir.mkdir(parents=True, exist_ok=True)
            try:
                current_level = rgb
                owns_current = False
                for z in range(max_zoom, -1, -1):
                    lw, lh = level_dimensions(width, height, z, max_zoom)
                    if z < max_zoom:
                        next_level = current_level.resize(
                            (lw, lh), Image.Resampling.LANCZOS
                        )
                        if owns_current:
                            current_level.close()
                        current_level = next_level
                        owns_current = True

                    z_dir = tmp_dir / str(z)
                    z_dir.mkdir(parents=True, exist_ok=True)
                    cols = max(1, int(math.ceil(lw / tile_size)))
                    rows = max(1, int(math.ceil(lh / tile_size)))
                    for ty in range(rows):
                        y0 = ty * tile_size
                        y1 = min(lh, y0 + tile_size)
                        for tx in range(cols):
                            x0 = tx * tile_size
                            x1 = min(lw, x0 + tile_size)
                            tile = current_level.crop((x0, y0, x1, y1))
                            tile.save(
                                z_dir / f"{tx}_{ty}.jpg",
                                "JPEG",
                                quality=85,
                                optimize=True,
                            )
                            tile.close()
                            tile_count += 1
                if owns_current:
                    current_level.close()

                if target_dir.exists():
                    shutil.rmtree(target_dir)
                os.replace(tmp_dir, target_dir)
                tiles_built = True
            except Exception:
                if tmp_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
        else:
            for z in range(max_zoom + 1):
                cols, rows = level_grid_shape(
                    width, height, z, max_zoom, tile_size
                )
                tile_count += cols * rows

        return {
            "width": width,
            "height": height,
            "size": file_size,
            "midwidth": mid_w,
            "midheight": mid_h,
            "midsize": mid_sz,
            "thumbwidth": thumb_w,
            "thumbheight": thumb_h,
            "thumbsize": thumb_sz,
            "max_zoom": max_zoom,
            "tiles_built": tiles_built,
            "tile_count": tile_count,
        }
    finally:
        rgb.close()


def scale_legacy_label_to_full_pixels(
    photo: Photo, label: PhotoLabel
) -> dict[str, int | float | str]:
    """Scale a legacy 750px-mid-space PhotoLabel box to full original photo pixel coordinates."""
    base_w = photo.midwidth if photo.midwidth and photo.midwidth > 0 else photo.width
    base_h = photo.midheight if photo.midheight and photo.midheight > 0 else photo.height
    sx = (photo.width / base_w) if base_w > 0 else 1.0
    sy = (photo.height / base_h) if base_h > 0 else 1.0

    left = max(0.0, min(float(photo.width), label.left * sx))
    top = max(0.0, min(float(photo.height), label.top * sy))
    width = max(4.0, min(float(photo.width) - left, label.width * sx))
    height = max(4.0, min(float(photo.height) - top, label.height * sy))

    return {
        "id": label.id,
        "left": round(left, 1),
        "top": round(top, 1),
        "width": round(width, 1),
        "height": round(height, 1),
        "text": label.text,
    }


def scan_tag_photos(
    session: Session,
    tag: Tag,
    *,
    thumb_root: Path,
    mid_root: Path,
    tile_root: Path,
    thumb_max: int = 150,
    mid_max: int = 750,
    tile_size: int = 256,
    force_tiles: bool = False,
) -> Iterator[str]:
    """Scan tag.photopath, sync Photo rows, and build thumb/mid/tile pyramids while yielding progress lines."""
    raw_path = (tag.photopath or "").strip()
    if not raw_path:
        yield f"[{tag.name}] Kein Foto-Verzeichnis eingetragen.\n"
        return

    album_dir = Path(raw_path)
    if not album_dir.is_dir():
        yield f"[{tag.name}] Verzeichnis {raw_path!r} nicht gefunden.\n"
        return

    disk_files = list_album_image_files(album_dir)
    existing_photos = {
        p.name: p
        for p in session.scalars(
            select(Photo)
            .options(selectinload(Photo.labels))
            .where(Photo.tag_id == tag.id)
        ).all()
    }

    yield f"[{tag.name}] Scanne {len(disk_files)} Bilddatei(en) in {album_dir} …\n"

    for fname in disk_files:
        src = album_dir / fname
        st_size = src.stat().st_size
        existing = existing_photos.pop(fname, None)

        if (
            existing is not None
            and not force_tiles
            and existing.size == st_size
            and has_tile_pyramid(tile_root, existing.hash)
            and (thumb_root / f"{existing.hash}.jpg").is_file()
            and (mid_root / f"{existing.hash}.jpg").is_file()
        ):
            mz = compute_max_zoom(existing.width, existing.height, tile_size)
            yield (
                f"  {fname}: {existing.width}×{existing.height} "
                f"({format_filesize(existing.size)}) – aktuell ({mz + 1} Zoom-Stufen vorhanden)\n"
            )
            continue

        md5_hex = compute_file_md5(src)

        clash = session.scalar(
            select(Photo)
            .options(selectinload(Photo.tag))
            .where(
                Photo.hash == md5_hex,
                *(
                    (Photo.id != existing.id,)
                    if existing is not None
                    else ()
                ),
            )
        )
        if clash is not None:
            clash_tag_name = clash.tag.name if clash.tag is not None else f"tag#{clash.tag_id}"
            yield (
                f"  {fname}: übersprungen – identische Bilddatei (MD5 {md5_hex[:12]}…) "
                f"ist bereits unter {clash_tag_name}/{clash.name} registriert.\n"
            )
            continue

        preserve_size = (
            (existing.width, existing.height)
            if existing is not None
            else None
        )
        metrics = build_photo_derivatives(
            src,
            md5_hex,
            thumb_root=thumb_root,
            mid_root=mid_root,
            tile_root=tile_root,
            thumb_max=thumb_max,
            mid_max=mid_max,
            tile_size=tile_size,
            force_tiles=force_tiles,
            preserve_untransposed_size=preserve_size,
        )

        if existing is None:
            photo_obj = Photo(
                name=fname,
                hash=md5_hex,
                tag_id=tag.id,
                width=int(metrics["width"]),
                height=int(metrics["height"]),
                size=int(metrics["size"]),
                thumbwidth=int(metrics["thumbwidth"]),
                thumbheight=int(metrics["thumbheight"]),
                thumbsize=int(metrics["thumbsize"]),
                midwidth=int(metrics["midwidth"]),
                midheight=int(metrics["midheight"]),
                midsize=int(metrics["midsize"]),
                allow_labels=False,
            )
            session.add(photo_obj)
            session.flush()
        elif existing.hash != md5_hex or existing.size != int(metrics["size"]):
            # Only touch the database row if the underlying image file actually changed.
            existing.hash = md5_hex
            existing.width = int(metrics["width"])
            existing.height = int(metrics["height"])
            existing.size = int(metrics["size"])
            existing.thumbwidth = int(metrics["thumbwidth"])
            existing.thumbheight = int(metrics["thumbheight"])
            existing.thumbsize = int(metrics["thumbsize"])
            existing.midwidth = int(metrics["midwidth"])
            existing.midheight = int(metrics["midheight"])
            existing.midsize = int(metrics["midsize"])
            session.flush()
        levels = int(metrics["max_zoom"]) + 1
        t_cnt = int(metrics["tile_count"])
        action = "Kacheln neu erzeugt" if metrics["tiles_built"] else "Kacheln geprüft"
        yield (
            f"  {fname}: {metrics['width']}×{metrics['height']} "
            f"({format_filesize(int(metrics['size']))}) -> {levels} Zoom-Stufe(n), "
            f"{t_cnt} Kachel(n) ({action})\n"
        )

    removed_hashes: list[str] = []
    for orphan_name, orphan_photo in sorted(existing_photos.items()):
        if is_safe_path_component(orphan_name) and (album_dir / orphan_name).exists():
            continue
        if orphan_photo.labels:
            yield (
                f"  WARNUNG: {orphan_name} fehlt im Dateisystem, wird aber wegen "
                f"{len(orphan_photo.labels)} vorhandener Beschriftung(en) in der Datenbank behalten.\n"
            )
        else:
            removed_hashes.append(orphan_photo.hash)
            session.delete(orphan_photo)
            yield f"  Entfernt: {orphan_name} (nicht mehr im Verzeichnis vorhanden)\n"

    session.flush()
    if removed_hashes and has_app_context():
        tile_cache = current_app.extensions.get("verified_photo_tile_keys")
        if isinstance(tile_cache, set):
            tile_cache.clear()
    for dead_hash in removed_hashes:
        if _is_md5_hex(dead_hash):
            shutil.rmtree(tile_root / dead_hash, ignore_errors=True)
            for flat_dir in (mid_root, thumb_root):
                (flat_dir / f"{dead_hash}.jpg").unlink(missing_ok=True)


@click.command("scan-photos")
@click.option(
    "--tag",
    "tag_name",
    default=None,
    help="Scan only a single tag by name (default: all tags with photopath).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Rebuild thumbnails, midsize images, and tile pyramids even if already present.",
)
def scan_photos_command(tag_name: str | None, force: bool) -> None:
    """Scan photo directories and generate multi-resolution 256px zoom tile pyramids."""
    app = current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(app)
    factory = app.extensions["sqlalchemy_session_factory"]
    thumb_root = Path(app.config["THUMB_PATH"])
    mid_root = Path(app.config["MID_PATH"])
    tile_root = Path(app.config["TILE_PATH"])
    thumb_max = int(app.config["THUMB_SIZE"])
    mid_max = int(app.config["MID_SIZE"])
    tile_size = int(app.config["TILE_SIZE"])
    instance_name = str(app.config["INSTANCE_NAME"])

    with factory() as session:
        stmt = (
            select(Tag)
            .join(Instance, Tag.instance_id == Instance.id)
            .where(
                Instance.name == instance_name,
                Tag.photopath.is_not(None),
                Tag.photopath != "",
            )
            .order_by(Tag.id)
        )
        if tag_name:
            stmt = stmt.where(Tag.name == tag_name)

        tags = session.scalars(stmt).all()
        if not tags:
            click.echo("Keine passenden Tags mit Foto-Verzeichnis gefunden.")
            return

        scanned = 0
        for t in tags:
            raw = (t.photopath or "").strip()
            if not raw or not Path(raw).is_dir():
                click.echo(f"[{t.name}] Übersprungen ({raw} nicht vorhanden).")
                continue
            for line in scan_tag_photos(
                session,
                t,
                thumb_root=thumb_root,
                mid_root=mid_root,
                tile_root=tile_root,
                thumb_max=thumb_max,
                mid_max=mid_max,
                tile_size=tile_size,
                force_tiles=force,
            ):
                click.echo(line, nl=False)
            session.commit()
            scanned += 1

        click.echo(f"Fertig ({scanned} Fotoalbum/Fotoalben verarbeitet).")


def _is_md5_hex(value: str) -> bool:
    return len(value) == 32 and all(ch in "0123456789abcdef" for ch in value)


def _dir_tree_stats(root: Path) -> tuple[int, int]:
    files = 0
    total_bytes = 0
    for dirpath, _, filenames in os.walk(root):
        base = Path(dirpath)
        for fn in filenames:
            try:
                total_bytes += (base / fn).stat().st_size
                files += 1
            except OSError:
                pass
    return files, total_bytes


def count_orphan_photo_derivatives(
    active_hashes: set[str],
    *,
    tile_root: Path,
    mid_root: Path | None = None,
    thumb_root: Path | None = None,
) -> int:
    """Count distinct orphaned MD5 photo hashes present on disk in tile/mid/thumb cache but absent from DB."""
    orphan_hashes: set[str] = set()
    if tile_root.is_dir():
        for entry in os.listdir(tile_root):
            if _is_md5_hex(entry) and entry not in active_hashes and (tile_root / entry).is_dir():
                orphan_hashes.add(entry)
    for flat_dir in (mid_root, thumb_root):
        if flat_dir is not None and flat_dir.is_dir():
            for entry in os.listdir(flat_dir):
                if entry.endswith(".jpg"):
                    stem = entry[:-4]
                    if _is_md5_hex(stem) and stem not in active_hashes:
                        orphan_hashes.add(stem)
    return len(orphan_hashes)


def clean_orphan_photo_derivatives(
    active_hashes: set[str],
    *,
    tile_root: Path,
    mid_root: Path | None = None,
    thumb_root: Path | None = None,
) -> dict[str, int]:
    """Delete cached tile directories and mid/thumb JPEGs whose MD5 hash is no longer in the photo table."""
    orphan_hashes: set[str] = set()
    removed_files = 0
    freed_bytes = 0

    if tile_root.is_dir():
        for entry in sorted(os.listdir(tile_root)):
            if not _is_md5_hex(entry) or entry in active_hashes:
                continue
            target_dir = tile_root / entry
            if target_dir.is_dir():
                f_cnt, b_cnt = _dir_tree_stats(target_dir)
                shutil.rmtree(target_dir, ignore_errors=True)
                orphan_hashes.add(entry)
                removed_files += f_cnt
                freed_bytes += b_cnt

    for flat_dir in (mid_root, thumb_root):
        if flat_dir is not None and flat_dir.is_dir():
            for entry in sorted(os.listdir(flat_dir)):
                if not entry.endswith(".jpg"):
                    continue
                stem = entry[:-4]
                if not _is_md5_hex(stem) or stem in active_hashes:
                    continue
                fp = flat_dir / entry
                try:
                    freed_bytes += fp.stat().st_size
                    fp.unlink()
                    orphan_hashes.add(stem)
                    removed_files += 1
                except OSError:
                    pass

    return {
        "removed_hashes": len(orphan_hashes),
        "removed_files": removed_files,
        "freed_bytes": freed_bytes,
    }


@click.command("clean-photo-cache")
def clean_photo_cache_command() -> None:
    """Remove orphaned tile pyramids, midsize images, and thumbnails no longer referenced by any DB photo."""
    app = current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(app)
    factory = app.extensions["sqlalchemy_session_factory"]
    tile_root = Path(app.config["TILE_PATH"])
    mid_root = Path(app.config["MID_PATH"])
    thumb_root = Path(app.config["THUMB_PATH"])

    with factory() as session:
        active_hashes = set(session.scalars(select(Photo.hash)).all())

    stats = clean_orphan_photo_derivatives(
        active_hashes,
        tile_root=tile_root,
        mid_root=mid_root,
        thumb_root=thumb_root,
    )
    click.echo(
        f"Aufgeräumt: {stats['removed_hashes']} verwaiste Bild-Hashes entfernt "
        f"({stats['removed_files']} Cache-Dateien, {format_filesize(stats['freed_bytes'])} freigegeben)."
    )


def init_app(app: Flask) -> None:
    app.cli.add_command(scan_photos_command)
    app.cli.add_command(clean_photo_cache_command)
