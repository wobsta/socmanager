from __future__ import annotations

import io
import json
from pathlib import Path
import re
import shutil

from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from socmanager.helpers.photos import (
    clean_orphan_photo_derivatives,
    compute_max_zoom,
    has_tile_pyramid,
    level_dimensions,
    level_grid_shape,
    scale_legacy_label_to_full_pixels,
    scan_tag_photos,
)
from socmanager.models import Photo, PhotoLabel, Tag
from tests.conftest import REPO_ROOT, set_auth_cookie

SAMPLE_BANNER = REPO_ROOT / "socmanager" / "static" / "banner.jpg"


def _prepare_distinct_photos_from_banner(dest_dir: Path) -> None:
    """Create two distinct high-res test JPEGs derived from static/banner.jpg (2400px wide)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SAMPLE_BANNER, dest_dir / "01_chor_gesamt.jpg")
    with Image.open(SAMPLE_BANNER) as im:
        w, h = im.size
        cropped = im.crop((120, 0, w - 80, h))
        cropped.save(dest_dir / "02_chor_ausschnitt.jpg", "JPEG", quality=88)


def test_tile_pyramid_geometry_edge_tiles_and_duplicate_or_orphan_handling(
    db_session: Session, soc_world: dict, tmp_path: Path
):
    assert SAMPLE_BANNER.is_file()
    with Image.open(SAMPLE_BANNER) as banner_im:
        orig_w, orig_h = banner_im.size
    assert orig_w == 2400

    max_z = compute_max_zoom(orig_w, orig_h, 256)
    assert max_z == 4
    assert level_dimensions(orig_w, orig_h, 4, max_z) == (orig_w, orig_h)
    assert level_grid_shape(orig_w, orig_h, 4, max_z, 256) == (
        10,
        (orig_h + 255) // 256,
    )
    assert level_grid_shape(orig_w, orig_h, 0, max_z, 256) == (1, 1)

    album_dir = tmp_path / "photos" / "20261120_peri"
    _prepare_distinct_photos_from_banner(album_dir)

    thumb_dir = tmp_path / "spool" / "thumb"
    mid_dir = tmp_path / "spool" / "mid"
    tile_dir = tmp_path / "spool" / "tiles"

    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    peri_tag.photopath = str(album_dir)
    peri_tag.photographer = "Max Fototest"
    db_session.commit()

    lines = list(
        scan_tag_photos(
            db_session,
            peri_tag,
            thumb_root=thumb_dir,
            mid_root=mid_dir,
            tile_root=tile_dir,
        )
    )
    db_session.commit()
    log_out = "".join(lines)
    assert "01_chor_gesamt.jpg" in log_out
    assert "02_chor_ausschnitt.jpg" in log_out
    assert "5 Zoom-Stufe(n)" in log_out

    photos = db_session.scalars(
        select(Photo)
        .where(Photo.tag_id == peri_tag.id)
        .order_by(Photo.name)
    ).all()
    assert len(photos) == 2

    p1 = photos[0]
    assert p1.name == "01_chor_gesamt.jpg"
    assert p1.width == orig_w
    assert p1.height == orig_h
    assert p1.midwidth == 750
    assert p1.thumbwidth == 150
    assert has_tile_pyramid(tile_dir, p1.hash)

    # Verify right-bottom edge tile at full resolution (z=4, x=9, y=rows-1) is exact-cropped, NOT stretched to 256x256
    cols_z4, rows_z4 = level_grid_shape(orig_w, orig_h, 4, max_z, 256)
    edge_tile = tile_dir / p1.hash / "4" / f"{cols_z4 - 1}_{rows_z4 - 1}.jpg"
    assert edge_tile.is_file()
    with Image.open(edge_tile) as et:
        assert et.size == (
            orig_w - (cols_z4 - 1) * 256,
            orig_h - (rows_z4 - 1) * 256,
        )

    # Verify legacy 750px-mid-space PhotoLabel scales accurately to full resolution
    lbl = PhotoLabel(
        photo_id=p1.id,
        left=150,
        top=30,
        width=45,
        height=45,
        text="Clara Sängerin",
    )
    db_session.add(lbl)
    db_session.commit()

    scaled = scale_legacy_label_to_full_pixels(p1, lbl)
    expected_sx = p1.width / p1.midwidth
    assert abs(float(scaled["left"]) - 150 * expected_sx) < 0.2
    assert abs(float(scaled["width"]) - 45 * expected_sx) < 0.2
    assert scaled["text"] == "Clara Sängerin"

    # Duplicate MD5 file in another tag is skipped gracefully without UniqueViolation
    other_album = tmp_path / "photos" / "dup_album"
    other_album.mkdir(parents=True)
    shutil.copyfile(SAMPLE_BANNER, other_album / "same_banner.jpg")
    gerontius_tag: Tag = soc_world["tags"]["Gerontius"]
    gerontius_tag.photopath = str(other_album)
    db_session.commit()

    dup_log = "".join(
        scan_tag_photos(
            db_session,
            gerontius_tag,
            thumb_root=thumb_dir,
            mid_root=mid_dir,
            tile_root=tile_dir,
        )
    )
    assert "übersprungen – identische Bilddatei" in dup_log

    # Orphan removal: unlabeled 02_chor_ausschnitt.jpg is removed (along with its cached tiles/mid/thumb!)
    # when deleted from disk, whereas labeled 01_chor_gesamt.jpg is protected from accidental DB deletion!
    p2_hash = photos[1].hash
    assert has_tile_pyramid(tile_dir, p2_hash)
    (album_dir / "02_chor_ausschnitt.jpg").unlink()
    (album_dir / "01_chor_gesamt.jpg").unlink()
    orphan_log = "".join(
        scan_tag_photos(
            db_session,
            peri_tag,
            thumb_root=thumb_dir,
            mid_root=mid_dir,
            tile_root=tile_dir,
        )
    )
    db_session.commit()
    assert "Entfernt: 02_chor_ausschnitt.jpg" in orphan_log
    assert "WARNUNG: 01_chor_gesamt.jpg fehlt im Dateisystem" in orphan_log
    assert not (tile_dir / p2_hash).exists()
    assert not (mid_dir / f"{p2_hash}.jpg").exists()
    assert not (thumb_dir / f"{p2_hash}.jpg").exists()
    remaining = db_session.scalars(
        select(Photo).where(Photo.tag_id == peri_tag.id)
    ).all()
    assert [r.name for r in remaining] == ["01_chor_gesamt.jpg"]


def test_admin_photo_scan_and_member_album_and_zoom_viewer(
    make_app, db_session: Session, soc_world: dict, tmp_path: Path
):
    photo_root = tmp_path / "photos"
    album_dir = photo_root / "20261120_peri"
    _prepare_distinct_photos_from_banner(album_dir)

    spool = tmp_path / "spool"
    app = make_app(
        ADMIN_ONLY_LOGIN=False,
        PHOTO_PATH=photo_root,
        THUMB_PATH=spool / "thumb",
        MID_PATH=spool / "mid",
        TILE_PATH=spool / "tiles",
    )

    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    client = app.test_client()

    # Non-admin cannot access Tag photo scan
    set_auth_cookie(app, client, soc_world["member"])
    assert (
        client.get(f"/member/admin/tag/{peri_tag.id}/scan-photos.html").status_code
        == 403
    )

    # Admin configures photopath in the Tag Editor -> redirects straight to tag photo scan
    set_auth_cookie(app, client, soc_world["admin"])
    r_edit_tag = client.post(
        f"/member/admin/tag/{peri_tag.id}/edit.html",
        data={
            "name": peri_tag.name,
            "description": peri_tag.description or "",
            "visible": "y",
            "photopath": str(album_dir),
            "photographer": "Fotostudio Augsburg",
            "recording": "",
            "rescan_photos": "y",
        },
    )
    assert r_edit_tag.status_code == 302
    assert f"/member/admin/tag/{peri_tag.id}/scan-photos.html" in r_edit_tag.headers[
        "Location"
    ]

    r_scan_page = client.get(f"/member/admin/tag/{peri_tag.id}/scan-photos.html")
    assert r_scan_page.status_code == 200
    assert 'id="progress_frame"' in r_scan_page.get_data(as_text=True)

    r_stream = client.post(
        f"/member/admin/tag/{peri_tag.id}/scan-photos.txt",
        data={},
    )
    assert r_stream.status_code == 200
    assert r_stream.headers.get("X-Accel-Buffering") == "no"
    assert "Scan abgeschlossen." in r_stream.get_data(as_text=True)

    r_tag_after = client.get(f"/member/admin/tag/{peri_tag.id}/edit.html")
    assert "2&nbsp;Fotos ✓" in r_tag_after.get_data(as_text=True)

    # Add a Who-is-Who PhotoLabel on the first photo
    p1 = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "01_chor_gesamt.jpg"
        )
    )
    assert p1 is not None
    db_session.add(
        PhotoLabel(
            photo_id=p1.id,
            left=200,
            top=40,
            width=50,
            height=50,
            text="Stefan Testadmin",
        )
    )
    db_session.commit()

    # Switch to regular choir member and browse albums + zoom viewer + tiles
    set_auth_cookie(app, client, soc_world["member"])

    assert client.get("/member/photos").status_code == 302
    r_list = client.get("/member/photos.html")
    assert r_list.status_code == 200
    list_html = r_list.get_data(as_text=True)
    assert "Robert Schumann: Nachtlied / Das Paradies und die Peri" in list_html
    assert "Fotostudio Augsburg" in list_html
    assert "Who-is-Who (1&nbsp;beschriftetes Foto):" in list_html
    assert "01_chor_gesamt.jpg" in list_html

    r_album = client.get("/member/photos/nachtliedperi/index.html")
    assert r_album.status_code == 200
    album_html = r_album.get_data(as_text=True)
    assert "← Zurück zu den Fotoalben" in album_html
    assert "01_chor_gesamt.jpg" in album_html
    assert "02_chor_ausschnitt.jpg" in album_html
    assert "1&nbsp;Name" in album_html

    # Single photo DeepZoom viewer page
    r_viewer = client.get(
        "/member/photos/nachtliedperi/index.html?photo=01_chor_gesamt.jpg"
    )
    assert r_viewer.status_code == 200
    viewer_html = r_viewer.get_data(as_text=True)
    assert "← Zurück zu den Fotoalben" in viewer_html
    assert "← Zurück zum aktuellen Album" in viewer_html
    assert "Original herunterladen" in viewer_html
    assert "Who-is-Who (1)" in viewer_html
    assert "1:1 (100&nbsp;%)" in viewer_html
    assert "2:1 (200&nbsp;%)" in viewer_html
    assert 'id="photo-zoom-pct"' in viewer_html
    assert "Nächstes Foto →" in viewer_html
    assert "02_chor_ausschnitt.jpg" in viewer_html

    m = re.search(
        r'<script type="application/json" id="photo-viewer-config">\s*(\{.*?\})\s*</script>',
        viewer_html,
        re.DOTALL,
    )
    assert m is not None
    cfg_json = json.loads(m.group(1))
    assert cfg_json["tilesReady"] is True
    assert cfg_json["maxZoom"] == 4
    assert cfg_json["width"] == 2400
    assert len(cfg_json["labels"]) == 1
    assert cfg_json["labels"][0]["text"] == "Stefan Testadmin"
    assert cfg_json["nextPhoto"]["name"] == "02_chor_ausschnitt.jpg"

    # In-place JSON transition endpoint for jump-free prev/next navigation
    r_next_json = client.get(
        "/member/photos/nachtliedperi/index.html?photo=02_chor_ausschnitt.jpg&json=1"
    )
    assert r_next_json.status_code == 200
    next_payload = r_next_json.get_json()
    assert next_payload["name"] == "02_chor_ausschnitt.jpg"
    assert next_payload["photoIndex"] == 2
    assert next_payload["prevPhoto"]["name"] == "01_chor_gesamt.jpg"
    assert next_payload["nextPhoto"] is None

    # Fetch actual tiles, thumbnail, midsize, and original download
    r_tile = client.get(
        f"/member/photos/nachtliedperi/tiles/{p1.hash}/0/0_0.jpg"
    )
    assert r_tile.status_code == 200
    assert r_tile.mimetype == "image/jpeg"
    with Image.open(io.BytesIO(r_tile.data)) as tim:
        assert tim.size[0] <= 256 and tim.size[1] <= 256

    # Mismatched tag/hash returns 404
    assert (
        client.get(f"/member/photos/Gerontius/tiles/{p1.hash}/0/0_0.jpg").status_code
        == 404
    )

    r_thumb = client.get(
        "/member/photos/nachtliedperi/01_chor_gesamt.jpg?type=thumb"
    )
    assert r_thumb.status_code == 200
    assert r_thumb.mimetype == "image/jpeg"
    assert f"tile0-{p1.hash}" in r_thumb.headers.get("ETag", "")
    # Even if legacy thumb/<hash>.jpg is deleted, ?type=thumb still serves directly from tiles/<hash>/0/0_0.jpg!
    (spool / "thumb" / f"{p1.hash}.jpg").unlink()
    assert (
        client.get(
            "/member/photos/nachtliedperi/01_chor_gesamt.jpg?type=thumb"
        ).status_code
        == 200
    )

    r_mid = client.get(
        "/member/photos/nachtliedperi/01_chor_gesamt.jpg?type=mid"
    )
    assert r_mid.status_code == 200

    r_orig = client.get(
        "/member/photos/nachtliedperi/01_chor_gesamt.jpg?download=1"
    )
    assert r_orig.status_code == 200
    assert "attachment" in r_orig.headers.get("Content-Disposition", "")
    assert len(r_orig.data) == SAMPLE_BANNER.stat().st_size

    # Verify CLI/helper orphan cache cleanup removes orphaned MD5 folders while preserving active tiles
    orphan_md5 = "ffffffffffffffffffffffffffffffff"
    orphan_tile_dir = spool / "tiles" / orphan_md5 / "0"
    orphan_tile_dir.mkdir(parents=True, exist_ok=True)
    (orphan_tile_dir / "0_0.jpg").write_bytes(b"orphan-tile")

    active_hashes = set(db_session.scalars(select(Photo.hash)).all())
    stats = clean_orphan_photo_derivatives(
        active_hashes,
        tile_root=spool / "tiles",
        mid_root=spool / "mid",
        thumb_root=spool / "thumb",
    )
    assert stats["removed_hashes"] == 1
    assert not (spool / "tiles" / orphan_md5).exists()
    assert has_tile_pyramid(spool / "tiles", p1.hash)


def test_spool_path_auto_derives_tile_path_and_preserves_explicit_overrides(
    tmp_path: Path,
) -> None:
    from socmanager import create_app

    custom_spool = tmp_path / "var_lib_soc"
    app_auto = create_app({"TESTING": True, "SPOOL_PATH": str(custom_spool)})
    assert Path(app_auto.config["TILE_PATH"]) == custom_spool / "tiles"
    assert Path(app_auto.config["THUMB_PATH"]) == custom_spool / "thumb"
    assert Path(app_auto.config["MID_PATH"]) == custom_spool / "mid"
    assert (
        Path(app_auto.config["SUBSCRIPTION_PASSWDFILE"])
        == custom_spool / "webdav-passwd"
    )

    explicit_tiles = tmp_path / "elsewhere_tiles"
    app_explicit = create_app(
        {
            "TESTING": True,
            "SPOOL_PATH": str(custom_spool),
            "TILE_PATH": str(explicit_tiles),
        }
    )
    assert Path(app_explicit.config["TILE_PATH"]) == explicit_tiles
    assert Path(app_explicit.config["THUMB_PATH"]) == custom_spool / "thumb"

