from __future__ import annotations

from pathlib import Path

from PIL import Image
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from socmanager.helpers.faces import (
    DetectedFace,
    boxes_overlap,
    find_overlapping_indices,
    nms_detections,
    pack_embedding,
    plan_detection_windows,
    polygon_intersects_rect,
    reset_whoiswho_data,
)
from socmanager.helpers.photos import scan_tag_photos
from socmanager.models import Member, Photo, PhotoFace, PhotoLabel, Tag
from tests.conftest import set_auth_cookie
from tests.test_photos import SAMPLE_BANNER, _prepare_distinct_photos_from_banner


class SyntheticThresholdFaceEngine:
    """Deterministic local FaceEngine simulating bright front-row, dim back-row, and outside-choir faces."""

    model_name = "synthetic_threshold_v1"

    def __init__(self) -> None:
        self.embedding_calls = 0

    def status(self) -> tuple[bool, str]:
        return (True, "Synthetische Schwellwert-Engine aktiv.")

    def detect_in_rgb(
        self,
        rgb_crop: Image.Image,
        *,
        det_thresh: float | None = None,
    ) -> list[DetectedFace]:
        w, h = rgb_crop.size
        # Emit synthetic full-image detections only on the whole-ROI pass (skip 1280/640 sub-windows).
        if w in (1280, 640):
            return []
        thresh = 0.35 if det_thresh is None else float(det_thresh)
        candidates = [
            (220, 85, 48, 56, 0.96),   # Bright front-row singer A
            (680, 92, 50, 58, 0.88),   # Bright front-row singer B
            (980, 110, 34, 40, 0.31),  # Dim church-shadow singer C (needs sensitive threshold <= 0.31!)
            (1002, 120, 36, 42, 0.14), # Partial overlap with C (IoU ~0.22 < 0.42 NMS!) triggered only at threshold <= 0.14
            (500, 470, 54, 60, 0.91),  # Orchestra player at bottom (outside tilted choir polygon!)
        ]
        dets: list[DetectedFace] = []
        for fx, fy, fw, fh, sc in candidates:
            if sc < thresh:
                continue
            if 0 <= fx and fx + fw <= w and 0 <= fy and fy + fh <= h:
                dets.append(
                    DetectedFace(left=fx, top=fy, width=fw, height=fh, score=sc)
                )
        return dets

    def extract_embedding(
        self,
        rgb_full: Image.Image,
        box: tuple[int, int, int, int],
        landmarks=None,
    ) -> bytes | None:
        self.embedding_calls += 1
        bx, by, _, _ = box
        vec = [0.0] * 16
        vec[0] = float(bx + 1)
        vec[1] = float(by + 1)
        return pack_embedding(vec)


def test_multiscale_native_640_windows_polygon_pruning_and_nms(tmp_path: Path):
    # Small partial-choir ROI -> single whole-ROI pass
    small_wins = plan_detection_windows((100, 50, 580, 420))
    assert small_wins == [(100, 50, 580, 420)]

    # Wide panorama ROI (4000 x 1600) -> whole-ROI pass + 1280 windows + native 1:1 640px windows!
    pano_wins = plan_detection_windows((0, 100, 4000, 1600))
    assert pano_wins[0] == (0, 100, 4000, 1600)
    assert any(ww == 1280 and wh == 1280 for _, _, ww, wh in pano_wins[1:])
    assert any(ww == 640 and wh == 640 for _, _, ww, wh in pano_wins[1:])
    assert max(wx + ww for wx, _, ww, _ in pano_wins[1:]) == 4000
    assert max(wy + wh for _, wy, _, wh in pano_wins[1:]) == 1700

    # Narrow tilted diagonal band prunes non-intersecting corner windows cleanly
    diag_poly = [(0, 100), (400, 100), (4000, 1500), (3600, 1700)]
    assert not polygon_intersects_rect(diag_poly, 3200, 100, 3900, 400)
    pruned_wins = plan_detection_windows((0, 100, 4000, 1600), poly=diag_poly)
    assert len(pruned_wins) < len(pano_wins)

    # NMS deduplicates overlapping multi-scale hits and suppresses partial edge-clipped boxes
    merged = nms_detections(
        [
            DetectedFace(left=300, top=120, width=60, height=70, score=0.95),
            DetectedFace(left=304, top=122, width=58, height=68, score=0.89),
            DetectedFace(left=315, top=130, width=25, height=30, score=0.72),
            DetectedFace(left=520, top=120, width=60, height=70, score=0.91),
        ]
    )
    assert [m.left for m in merged] == [300, 520]

    # Exact zero-overlap geometry helpers (touching edges allowed, positive area overlap flagged)
    assert not boxes_overlap((10, 10, 20, 20), (30, 10, 20, 20))
    assert boxes_overlap((10, 10, 21, 20), (30, 10, 20, 20))
    assert find_overlapping_indices([(10, 10, 25, 25), (30, 20, 25, 25), (100, 10, 20, 20)]) == {0, 1}

    # Adaptive window scaling keeps (1280, 640) up to 6400px and scales smoothly on 17693x4958 panoramas
    from socmanager.helpers.faces import choose_window_sizes

    assert choose_window_sizes((0, 0, 6400, 4200)) == (1280, 640)
    assert choose_window_sizes((0, 0, 17693, 4958)) == (3584, 1792)
    giant_wins = plan_detection_windows((0, 0, 17693, 4958))
    assert len(giant_wins) <= 75
    giant_half_choir = plan_detection_windows((0, 1200, 17693, 2400))
    assert len(giant_half_choir) <= 40

    # Pyramid ROI loader selects downsampled zoom level z < max_z when finest window >= 1280px
    from socmanager.helpers.faces import _load_detection_roi_image
    from socmanager.helpers.photos import compute_max_zoom, level_grid_shape

    fake_hash = "ab" * 16
    tile_root = tmp_path / "tiles"
    (tile_root / fake_hash / "0").mkdir(parents=True)
    Image.new("RGB", (256, 64), (80, 90, 100)).save(
        tile_root / fake_hash / "0" / "0_0.jpg", "JPEG"
    )
    max_z = compute_max_zoom(8192, 2048, 256)  # max_z = 5, z=4 is 4096x1024 (step=2)
    cols4, rows4 = level_grid_shape(8192, 2048, max_z - 1, max_z, 256)
    z4_dir = tile_root / fake_hash / str(max_z - 1)
    z4_dir.mkdir(parents=True)
    for ty in range(rows4):
        for tx in range(cols4):
            Image.new("RGB", (256, 256), (90, 100, 110)).save(
                z4_dir / f"{tx}_{ty}.jpg", "JPEG"
            )
    dummy_photo = Photo(
        name="pano.jpg",
        hash=fake_hash,
        tag_id=1,
        width=8192,
        height=2048,
        size=1000,
        thumbwidth=150,
        thumbheight=38,
        thumbsize=500,
        midwidth=750,
        midheight=188,
        midsize=2000,
        allow_labels=False,
    )
    pano_roi = (1024, 256, 6144, 1536)
    # 8192px wide full-choir windows -> choose_window_sizes((0, 0, 8192, 2048)) = (1664, 832);
    # with explicit 1600px windows (>= 2*640), _load_detection_roi_image uses z = max_z - 1 (sx = 0.5)!
    big_wins = plan_detection_windows(pano_roi, window_sizes=(3200, 1600))
    loaded = _load_detection_roi_image(
        dummy_photo, None, pano_roi, big_wins, tile_root=tile_root
    )
    assert loaded is not None
    roi_img, lx0, ly0, sx, sy = loaded
    try:
        assert sx == 0.5 and sy == 0.5
        assert lx0 == 512 and ly0 == 128
        assert roi_img.size == (3072, 768)
    finally:
        roi_img.close()


def test_ephemeral_chorbereich_threshold_tuning_cleanup_and_inplace_nav(
    make_app, db_session: Session, soc_world: dict, tmp_path: Path
):
    photo_root = tmp_path / "photos"
    album_dir = photo_root / "20261120_peri"
    _prepare_distinct_photos_from_banner(album_dir)
    with Image.open(album_dir / "01_chor_gesamt.jpg") as im:
        im.crop((40, 10, 900, 400)).save(
            album_dir / "03_kirche_aussen.jpg", "JPEG", quality=85
        )

    spool = tmp_path / "spool"
    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    peri_tag.photopath = str(album_dir)
    db_session.commit()

    list(
        scan_tag_photos(
            db_session,
            peri_tag,
            thumb_root=spool / "thumb",
            mid_root=spool / "mid",
            tile_root=spool / "tiles",
        )
    )
    db_session.commit()

    p1 = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "01_chor_gesamt.jpg"
        )
    )
    p3 = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "03_kirche_aussen.jpg"
        )
    )
    assert p1 is not None and p3 is not None

    engine = SyntheticThresholdFaceEngine()
    app = make_app(
        ADMIN_ONLY_LOGIN=False,
        PHOTO_PATH=photo_root,
        THUMB_PATH=spool / "thumb",
        MID_PATH=spool / "mid",
        TILE_PATH=spool / "tiles",
    )
    app.extensions["face_engine"] = engine
    client = app.test_client()

    # Non-admin blocked
    clara: Member = soc_world["member"]
    set_auth_cookie(app, client, clara)
    assert client.get("/member/admin/photos.html").status_code == 403

    # Admin opens overview & album: virgin state (no faces yet, no photo_region table in DB)
    admin_member: Member = soc_world["admin"]
    set_auth_cookie(app, client, admin_member)
    r_ov = client.get("/member/admin/photos.html")
    assert r_ov.status_code == 200
    assert "Fotos &amp; Who-is-Who" in r_ov.get_data(as_text=True)

    r_alb = client.get("/member/admin/photos/nachtliedperi/index.html")
    assert r_alb.status_code == 200
    assert "← Zurück zur Alben-Übersicht" in r_alb.get_data(as_text=True)

    # 1. Tilted 4-corner pulpit Chorbereich polygon (y ~ 15..325) excluding bottom orchestra face (y=470)
    #    with conservative threshold 0.55 -> catches 2 bright faces (0.96, 0.88), skips dim shadow face (0.31)!
    tilted_poly = [[10, 15], [1400, 40], [1380, 325], [0, 305]]
    r_det_strict = client.post(
        "/member/admin/photos/nachtliedperi/detect-photo.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "polygon": tilted_poly,
            "threshold": 0.55,
        },
    )
    assert r_det_strict.status_code == 200
    faces_strict = r_det_strict.get_json()["faces"]
    assert len(faces_strict) == 2
    assert [f["left"] for f in faces_strict] == [220, 680]
    assert engine.embedding_calls == 0

    # 2. Lower threshold to 0.25 -> wipes old set and creates a fresh 3-box set including x=980 (score 0.31)
    #    still with zero synchronous ArcFace embedding calls during interactive box layout!
    r_det_sens = client.post(
        "/member/admin/photos/nachtliedperi/detect-photo.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "polygon": tilted_poly,
            "threshold": 0.25,
        },
    )
    assert r_det_sens.status_code == 200
    faces_sens = r_det_sens.get_json()["faces"]
    assert len(faces_sens) == 3
    assert [f["left"] for f in faces_sens] == [220, 680, 980]
    assert engine.embedding_calls == 0

    # 3. Draw a manual box (+ Manuell ziehen -> det_score is None)
    r_manual = client.post(
        "/member/admin/photos/nachtliedperi/faces.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "left": 1150,
            "top": 105,
            "width": 44,
            "height": 52,
        },
    )
    assert r_manual.status_code == 200
    manual_id = r_manual.get_json()["created_id"]
    faces_with_man = r_manual.get_json()["faces"]
    assert [f["left"] for f in faces_with_man] == [220, 680, 980, 1150]
    assert any(f["id"] == manual_id and f["det_score"] is None for f in faces_with_man)
    assert all(
        set(f.keys())
        == {
            "id",
            "left",
            "top",
            "width",
            "height",
            "det_score",
            "member_id",
            "member_name",
            "confirmed_by_id",
            "confirmed_by_name",
            "match_score",
            "discarded",
        }
        for f in faces_with_man
    )

    # 4. Re-adjusting threshold to 0.55 starts completely fresh (wipes prior boxes including manual ones)
    r_det_fresh = client.post(
        "/member/admin/photos/nachtliedperi/detect-photo.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "polygon": tilted_poly,
            "threshold": 0.55,
        },
    )
    assert r_det_fresh.status_code == 200
    faces_fresh = r_det_fresh.get_json()["faces"]
    assert [f["left"] for f in faces_fresh] == [220, 680]

    # 5. Once threshold fits: add manual box + delete a single artifact box
    r_man_final = client.post(
        "/member/admin/photos/nachtliedperi/faces.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "left": 1150,
            "top": 105,
            "width": 44,
            "height": 52,
        },
    )
    assert r_man_final.status_code == 200

    # Manual box overlapping an existing box is rejected with HTTP 400!
    r_man_overlap = client.post(
        "/member/admin/photos/nachtliedperi/faces.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "left": 1160,
            "top": 115,
            "width": 40,
            "height": 45,
        },
    )
    assert r_man_overlap.status_code == 400
    assert "Überlappende Gesichtsbereiche" in r_man_overlap.get_json()["error"]

    first_auto_id = r_man_final.get_json()["faces"][0]["id"]
    r_del = client.post(
        f"/member/admin/photos/nachtliedperi/face/{first_auto_id}/delete.json",
        json={},
    )
    assert r_del.status_code == 200
    assert [f["left"] for f in r_del.get_json()["faces"]] == [680, 1150]

    # 6. Verify jump-free in-place JSON navigation & simplified HTML controls
    r_single_html = client.get(
        "/member/admin/photos/nachtliedperi/index.html?photo=01_chor_gesamt.jpg"
    )
    assert r_single_html.status_code == 200
    single_html = r_single_html.get_data(as_text=True)
    assert "← Zurück zur Alben-Übersicht" in single_html
    assert "← Zurück zum aktuellen Album" in single_html
    assert "Chorbereich festlegen" in single_html
    assert "+ Chorbereich festlegen" not in single_html
    assert "Gesichtsbereiche (" in single_html
    assert "Alle löschen" in single_html
    assert 'id="detect-spinner"' in single_html
    assert 'id="save-spinner"' in single_html
    assert "recomputeAndPatchOverlapStyles" in single_html
    assert "beforeunload" in single_html
    assert "Alle vorhandenen Gesichtsbereiche auf diesem Foto werden gelöscht. Fortfahren?" in single_html

    r_next_json = client.get(
        "/member/admin/photos/nachtliedperi/index.html?photo=02_chor_ausschnitt.jpg&json=1"
    )
    assert r_next_json.status_code == 200
    next_j = r_next_json.get_json()
    assert next_j["name"] == "02_chor_ausschnitt.jpg"
    assert next_j["faces"] == []
    assert "region" not in next_j

    # Virgin photos p2 & p3 were skipped without touching the DB
    db_session.expire_all()
    assert (
        db_session.scalars(
            select(PhotoFace).where(PhotoFace.photo_id == p3.id)
        ).all()
        == []
    )

    # 7. Auto-detect with ultra-low threshold 0.12 triggers an overlap conflict (x=980 & x=1002):
    #    NOT persisted to DB yet, returned as unsaved draft with overlaps=True!
    r_det_overlap = client.post(
        "/member/admin/photos/nachtliedperi/detect-photo.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "polygon": tilted_poly,
            "threshold": 0.12,
        },
    )
    assert r_det_overlap.status_code == 200
    ov_json = r_det_overlap.get_json()
    assert ov_json["saved"] is False
    assert ov_json["stats"]["status"] == "overlap_conflict"
    assert ov_json["stats"]["overlap_count"] == 2
    draft_faces = ov_json["faces"]
    assert len(draft_faces) == 4
    assert [f["left"] for f in draft_faces if f["overlaps"]] == [980, 1002]

    db_session.expire_all()
    assert (
        db_session.scalars(
            select(PhotoFace).where(PhotoFace.photo_id == p1.id)
        ).all()
        == []
    )

    # Trying to save unresolved overlapping draft faces is rejected server-side with HTTP 400!
    r_save_bad = client.post(
        "/member/admin/photos/nachtliedperi/faces/save.json",
        json={"photo_name": "01_chor_gesamt.jpg", "faces": draft_faces},
    )
    assert r_save_bad.status_code == 400

    # Delete the spurious overlapping box (x=1002) and save clean resolved set via save.json!
    resolved_draft = [f for f in draft_faces if f["left"] != 1002]
    r_save_ok = client.post(
        "/member/admin/photos/nachtliedperi/faces/save.json",
        json={"photo_name": "01_chor_gesamt.jpg", "faces": resolved_draft},
    )
    assert r_save_ok.status_code == 200
    assert r_save_ok.get_json()["saved"] is True
    assert [f["left"] for f in r_save_ok.get_json()["faces"]] == [220, 680, 980]
    # Saving resolved boxes is instantaneous and still performed zero ArcFace calls:
    assert engine.embedding_calls == 0

    # Triggering matching lazily extracts the 3 missing embeddings from 1:1 tiles once!
    r_match_lazy = client.post(
        "/member/admin/photos/match.json",
        json={"tag_name": "nachtliedperi", "photo_name": "01_chor_gesamt.jpg"},
    )
    assert r_match_lazy.status_code == 200
    assert r_match_lazy.get_json()["stats"]["embedded"] == 3
    assert engine.embedding_calls == 3

    # Subsequent matching finds all embeddings already populated (0 new calls)
    r_match_again = client.post(
        "/member/admin/photos/match.json",
        json={"tag_name": "nachtliedperi", "photo_name": "01_chor_gesamt.jpg"},
    )
    assert r_match_again.status_code == 200
    assert r_match_again.get_json()["stats"]["embedded"] == 0
    assert engine.embedding_calls == 3

    # Re-detecting at 0.55 reuses the 2 already-computed embeddings in memory
    r_det_reuse = client.post(
        "/member/admin/photos/nachtliedperi/detect-photo.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "polygon": tilted_poly,
            "threshold": 0.55,
        },
    )
    assert r_det_reuse.status_code == 200
    r_match_after_reuse = client.post(
        "/member/admin/photos/match.json",
        json={"tag_name": "nachtliedperi", "photo_name": "01_chor_gesamt.jpg"},
    )
    assert r_match_after_reuse.get_json()["stats"]["embedded"] == 0
    assert engine.embedding_calls == 3

    # 8. "Alle löschen" clears all Gesichtsbereiche on p1
    r_clear_faces = client.post(
        "/member/admin/photos/nachtliedperi/faces/clear.json",
        json={"photo_name": "01_chor_gesamt.jpg"},
    )
    assert r_clear_faces.status_code == 200
    assert r_clear_faces.get_json()["faces"] == []


def test_real_onnx_scrfd_arcface_engine_when_models_present():
    import pytest
    from socmanager.config import DefaultConfig
    from socmanager.helpers.faces import (
        OnnxScrfdArcFaceEngine,
        cosine_similarity,
        unpack_embedding,
    )

    engine = OnnxScrfdArcFaceEngine(DefaultConfig.FACE_MODELS_PATH)
    ok, reason = engine.status()
    if not ok:
        pytest.skip(reason)

    with Image.open(SAMPLE_BANNER) as im:
        rgb = im.convert("RGB")
        crop = rgb.crop((0, 0, 1280, rgb.height))
        dets_strict = engine.detect_in_rgb(crop, det_thresh=0.60)
        dets_sensitive = engine.detect_in_rgb(crop, det_thresh=0.25)
        assert len(dets_strict) >= 15
        assert len(dets_sensitive) >= len(dets_strict)

        e0 = unpack_embedding(
            engine.extract_embedding(
                crop,
                (
                    dets_strict[0].left,
                    dets_strict[0].top,
                    dets_strict[0].width,
                    dets_strict[0].height,
                ),
                dets_strict[0].landmarks,
            )
        )
        e0_repeat = unpack_embedding(
            engine.extract_embedding(
                crop,
                (
                    dets_strict[0].left,
                    dets_strict[0].top,
                    dets_strict[0].width,
                    dets_strict[0].height,
                ),
                dets_strict[0].landmarks,
            )
        )
        e1 = unpack_embedding(
            engine.extract_embedding(
                crop,
                (
                    dets_strict[1].left,
                    dets_strict[1].top,
                    dets_strict[1].width,
                    dets_strict[1].height,
                ),
                dets_strict[1].landmarks,
            )
        )
        assert len(e0) == 512
        assert cosine_similarity(e0, e0_repeat) > 0.999
        assert cosine_similarity(e0, e1) < 0.55


def test_reset_whoiswho_and_whoiswho_schema_constraints(
    db_session: Session, soc_world: dict
) -> None:
    import datetime
    import pytest
    from sqlalchemy.exc import IntegrityError
    from socmanager.models import MemberWhoiswho, PhotoEditLock, PhotoFaceExclusion

    db_tables = set(inspect(db_session.bind).get_table_names())
    assert {
        "photo_face",
        "photo_face_exclusion",
        "member_whoiswho",
        "photo_edit_lock",
    }.issubset(db_tables)
    assert "photo_region" not in db_tables
    assert "member_photo_pref" not in db_tables

    face_cols = {c.name for c in PhotoFace.__table__.columns}
    assert face_cols == {
        "id",
        "photo_id",
        "left",
        "top",
        "width",
        "height",
        "det_score",
        "landmarks",
        "embedding",
        "member_id",
        "confirmed_by_id",
        "match_score",
        "discarded",
        "created_at",
    }

    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    clara: Member = soc_world["member"]
    photo = Photo(
        name="reset_check.jpg",
        hash="a" * 32,
        tag_id=peri_tag.id,
        width=1600,
        height=1000,
        size=12345,
        thumbwidth=150,
        thumbheight=94,
        thumbsize=1000,
        midwidth=750,
        midheight=469,
        midsize=4000,
        allow_labels=True,
    )
    db_session.add(photo)
    db_session.flush()
    db_session.add(
        PhotoLabel(
            photo_id=photo.id,
            left=10,
            top=20,
            width=30,
            height=40,
            text="Clara Sängerin",
        )
    )
    f1 = PhotoFace(
        photo_id=photo.id,
        left=100,
        top=200,
        width=50,
        height=60,
        det_score=0.91,
        member_id=clara.id,
        confirmed_by_id=clara.id,
    )
    db_session.add(f1)
    db_session.flush()

    # Enforce at-most-once-per-photo uniqueness on (photo_id, member_id)
    with db_session.begin_nested():
        db_session.add(
            PhotoFace(
                photo_id=photo.id,
                left=300,
                top=200,
                width=50,
                height=60,
                det_score=0.85,
                member_id=clara.id,
            )
        )
        with pytest.raises(IntegrityError):
            db_session.flush()

    # Enforce discarded faces cannot hold member_id
    with db_session.begin_nested():
        db_session.add(
            PhotoFace(
                photo_id=photo.id,
                left=400,
                top=200,
                width=50,
                height=60,
                discarded=True,
                member_id=clara.id,
            )
        )
        with pytest.raises(IntegrityError):
            db_session.flush()

    db_session.add(PhotoFaceExclusion(face_id=f1.id, member_id=soc_world["admin"].id))
    db_session.add(
        PhotoEditLock(
            photo_id=photo.id,
            member_id=clara.id,
            expires_at=datetime.datetime.now() + datetime.timedelta(minutes=5),
        )
    )
    db_session.add(
        MemberWhoiswho(
            member_id=clara.id,
            enabled=True,
            avatar_source="face",
            avatar_face_id=f1.id,
            avatar_jpeg=b"fakejpeg",
            avatar_sha256="b" * 64,
        )
    )
    db_session.flush()

    res = reset_whoiswho_data(db_session, soc_world["instance"].id)
    assert res == {"deleted_faces": 1}
    assert db_session.scalars(select(PhotoFace)).all() == []
    assert db_session.scalars(select(PhotoFaceExclusion)).all() == []
    assert db_session.scalars(select(PhotoEditLock)).all() == []
    pref = db_session.get(MemberWhoiswho, clara.id)
    assert pref is not None and pref.avatar_source == "auto" and pref.avatar_jpeg is None
    assert len(db_session.scalars(select(PhotoLabel)).all()) == 1


def test_spatial_temporal_matcher_project_pool_exclusions_avatars_and_admin_editor(
    make_app, db_session: Session, soc_world: dict, tmp_path: Path
) -> None:
    import datetime
    import io
    from socmanager.helpers.whoiswho import match_tag_photos
    from socmanager.models import MemberWhoiswho, PhotoFaceExclusion, RecordingFile

    photo_root = tmp_path / "photos"
    spool = tmp_path / "spool"
    old_dir = photo_root / "20101115_brahms"
    new_dir = photo_root / "20261120_peri"
    old_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(SAMPLE_BANNER) as im:
        im.convert("RGB").crop((12, 8, 920, 420)).save(
            old_dir / "01_chor_gesamt.jpg", "JPEG", quality=84
        )
    _prepare_distinct_photos_from_banner(new_dir)

    inst = soc_world["instance"]
    old_tag = Tag(
        name="Brahmsrequiem",
        description="Johannes Brahms: Ein deutsches Requiem (Herbst 2010)",
        visible=True,
        photopath=str(old_dir),
        recording="brahmsrequiem",
        instance_id=inst.id,
        instance_order="a",
    )
    db_session.add(old_tag)
    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    peri_tag.photopath = str(new_dir)
    db_session.flush()

    # First .flac timestamps establish concert dates 2010-11-14 vs 2026-11-20
    db_session.add_all(
        [
            RecordingFile(
                tag_id=old_tag.id,
                filename="01_intro.flac",
                timestamp=datetime.datetime(2010, 11, 14, 19, 30),
                duration=120,
                size=1024,
                sha256="1" * 64,
                checksum_ok=True,
            ),
            RecordingFile(
                tag_id=peri_tag.id,
                filename="01_peri.flac",
                timestamp=datetime.datetime(2026, 11, 20, 19, 30),
                duration=120,
                size=1024,
                sha256="2" * 64,
                checksum_ok=True,
            ),
        ]
    )
    db_session.commit()

    for t in (old_tag, peri_tag):
        list(
            scan_tag_photos(
                db_session,
                t,
                thumb_root=spool / "thumb",
                mid_root=spool / "mid",
                tile_root=spool / "tiles",
            )
        )
    db_session.commit()

    p_old = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == old_tag.id, Photo.name == "01_chor_gesamt.jpg"
        )
    )
    p_wide = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "01_chor_gesamt.jpg"
        )
    )
    p_zoom = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "02_chor_ausschnitt.jpg"
        )
    )
    assert p_old is not None and p_wide is not None and p_zoom is not None

    admin_m: Member = soc_world["admin"]       # Tenor, in nachtliedperi
    clara: Member = soc_world["member"]        # Sopran, in nachtliedperi
    verein_m: Member = soc_world["verein"]     # Alt, in nachtliedperi
    outsider = Member(
        gender="male",
        firstname="Externer",
        lastname="Gast",
        instance_id=inst.id,
        instance_order="z1",
    )
    too_young = Member(
        gender="female",
        firstname="Junge",
        lastname="Sängerin",
        birthday=datetime.date(2005, 6, 1),  # Only 5 years old in 2010 (< 12 floor!), 21 in 2026
        instance_id=inst.id,
        instance_order="z2",
    )
    db_session.add_all([outsider, too_young])
    db_session.flush()
    old_tag.members.extend([admin_m, clara, too_young])
    if verein_m not in peri_tag.members:
        peri_tag.members.append(verein_m)
    peri_tag.members.append(too_young)
    db_session.commit()

    def vec_idx(i: int, blend: tuple[int, float] | None = None) -> bytes:
        v = [0.0] * 16
        v[i] = 1.0
        if blend is not None:
            v[blend[0]] = blend[1]
        return pack_embedding(v)

    # Confirmed reference embeddings:
    # - admin_m -> axis 0, clara -> axis 1, verein_m -> axis 2 (borderline visual score),
    # - outsider -> axis 3 (NOT in peri_tag.members -> must NEVER match on peri_tag!),
    # - too_young -> axis 4 (confirmed in 2026, must NOT match in 2010 when aged 5!)
    db_session.add_all(
        [
            PhotoFace(
                photo_id=p_old.id,
                left=100,
                top=100,
                width=50,
                height=50,
                embedding=vec_idx(0),
                member_id=admin_m.id,
                confirmed_by_id=admin_m.id,
            ),
            PhotoFace(
                photo_id=p_old.id,
                left=300,
                top=100,
                width=50,
                height=50,
                embedding=vec_idx(3),
                member_id=outsider.id,
                confirmed_by_id=admin_m.id,
            ),
            # Unassigned box on 2010 photo looking exactly like too_young (aged 5 in 2010 -> blocked!)
            PhotoFace(
                photo_id=p_old.id,
                left=500,
                top=100,
                width=50,
                height=50,
                embedding=vec_idx(4),
            ),
        ]
    )

    # On p_wide (scale ~50px): clara confirmed at x=200, y=120; verein_m confirmed right next to clara at x=280, y=120 (+1.6 * scale right!);
    # too_young confirmed at x=500, y=120 (aged 21 in 2026).
    db_session.add_all(
        [
            PhotoFace(
                photo_id=p_wide.id,
                left=200,
                top=120,
                width=50,
                height=50,
                embedding=vec_idx(1),
                member_id=clara.id,
                confirmed_by_id=admin_m.id,
            ),
            PhotoFace(
                photo_id=p_wide.id,
                left=280,
                top=120,
                width=50,
                height=50,
                embedding=vec_idx(2),
                member_id=verein_m.id,
                confirmed_by_id=admin_m.id,
            ),
            PhotoFace(
                photo_id=p_wide.id,
                left=500,
                top=120,
                width=50,
                height=50,
                embedding=vec_idx(4),
                member_id=too_young.id,
                confirmed_by_id=admin_m.id,
            ),
            # Outsider lookalike on p_wide -> stays unmatched because outsider is not in peri_tag!
            PhotoFace(
                photo_id=p_wide.id,
                left=700,
                top=120,
                width=50,
                height=50,
                embedding=vec_idx(3),
            ),
        ]
    )

    # On p_zoom (2x zoomed-in close-up, scale ~100px!):
    # - clara at x=100, y=150 (100x100) -> unambiguous visual hit (anchor!)
    # - right next to clara at x=260, y=150 (+1.6 * 100px!): verein_m in dim lighting (visual sim only ~0.41 < 0.45,
    #   rescued above 0.45 specifically by the cross-photo stage-formation bonus!)
    # - discarded box at x=600, y=150 looking like admin_m -> must remain discarded & unassigned!
    f_zoom_clara = PhotoFace(
        photo_id=p_zoom.id,
        left=100,
        top=150,
        width=100,
        height=100,
        embedding=vec_idx(1),
    )
    f_zoom_verein = PhotoFace(
        photo_id=p_zoom.id,
        left=260,
        top=150,
        width=100,
        height=100,
        embedding=vec_idx(2, blend=(8, 2.2)),  # cosine ~0.414 < 0.45 without spatial stage prior!
    )
    f_zoom_discarded = PhotoFace(
        photo_id=p_zoom.id,
        left=600,
        top=150,
        width=100,
        height=100,
        embedding=vec_idx(0),
        discarded=True,
    )
    db_session.add_all([f_zoom_clara, f_zoom_verein, f_zoom_discarded])
    db_session.commit()

    # 1. Birthday filter blocks 5-year-old match in 2010
    stats_old = match_tag_photos(db_session, old_tag)
    assert stats_old["auto_matched"] == 0

    # 2. Spatial-temporal matcher on peri_tag matches clara AND boosts neighbor verein_m on 2x zoomed photo,
    #    while leaving outsider-lookalike and discarded box unassigned!
    app = make_app(
        ADMIN_ONLY_LOGIN=False,
        PHOTO_PATH=photo_root,
        THUMB_PATH=spool / "thumb",
        MID_PATH=spool / "mid",
        TILE_PATH=spool / "tiles",
    )
    with app.app_context():
        stats_peri = match_tag_photos(db_session, peri_tag)
        db_session.commit()

    assert stats_peri["auto_matched"] == 2
    db_session.refresh(f_zoom_clara)
    db_session.refresh(f_zoom_verein)
    db_session.refresh(f_zoom_discarded)
    assert f_zoom_clara.member_id == clara.id
    assert f_zoom_verein.member_id == verein_m.id
    assert f_zoom_discarded.member_id is None and f_zoom_discarded.discarded is True

    # Outsider box on p_wide stayed unmatched
    outsider_face = db_session.scalar(
        select(PhotoFace).where(PhotoFace.photo_id == p_wide.id, PhotoFace.left == 700)
    )
    assert outsider_face is not None and outsider_face.member_id is None

    # Pre-computed 256x256 JPEG avatar was generated for clara!
    clara_pref = db_session.get(MemberWhoiswho, clara.id)
    assert clara_pref is not None and clara_pref.avatar_jpeg is not None
    with Image.open(io.BytesIO(clara_pref.avatar_jpeg)) as av_im:
        assert av_im.size == (256, 256)

    # 3. Exclusion ("Das bin ich nicht") prevents re-matching verein_m onto f_zoom_verein
    db_session.add(
        PhotoFaceExclusion(face_id=f_zoom_verein.id, member_id=verein_m.id)
    )
    db_session.commit()
    with app.app_context():
        match_tag_photos(db_session, peri_tag)
        db_session.commit()
    db_session.refresh(f_zoom_verein)
    assert f_zoom_verein.member_id is None

    # 4. Admin single-face assignment endpoints enforce project pool & per-photo uniqueness
    client = app.test_client()
    set_auth_cookie(app, client, admin_m)

    # Reject non-project member
    r_bad_outsider = client.post(
        f"/member/admin/photos/nachtliedperi/face/{outsider_face.id}/update.json",
        json={"action": "assign", "member_id": outsider.id},
    )
    assert r_bad_outsider.status_code == 400

    # Reject duplicate member already assigned on p_wide
    r_bad_dup = client.post(
        f"/member/admin/photos/nachtliedperi/face/{outsider_face.id}/update.json",
        json={"action": "assign", "member_id": clara.id},
    )
    assert r_bad_dup.status_code == 400

    # Assign admin_m (valid participant not yet on p_wide) -> freezes confirmed_by_id = admin_m.id
    r_ok_assign = client.post(
        f"/member/admin/photos/nachtliedperi/face/{outsider_face.id}/update.json",
        json={"action": "assign", "member_id": admin_m.id},
    )
    assert r_ok_assign.status_code == 200
    assigned_entry = next(
        f for f in r_ok_assign.get_json()["faces"] if f["id"] == outsider_face.id
    )
    assert assigned_entry["member_id"] == admin_m.id
    assert assigned_entry["confirmed_by_id"] == admin_m.id

    # Discard clears member_id and sets discarded=True
    r_disc = client.post(
        f"/member/admin/photos/nachtliedperi/face/{outsider_face.id}/update.json",
        json={"action": "discard"},
    )
    assert r_disc.status_code == 200
    disc_entry = next(
        f for f in r_disc.get_json()["faces"] if f["id"] == outsider_face.id
    )
    assert disc_entry["discarded"] is True and disc_entry["member_id"] is None


def test_member_whoiswho_search_reciprocity_avatar_upload_and_5min_collab_lock(
    make_app, db_session: Session, soc_world: dict, tmp_path: Path
) -> None:
    import io
    from socmanager.helpers.whoiswho import refresh_avatars_for_members
    from socmanager.models import MemberWhoiswho, PhotoFaceExclusion

    photo_root = tmp_path / "photos"
    spool = tmp_path / "spool"
    album_dir = photo_root / "20261120_peri"
    _prepare_distinct_photos_from_banner(album_dir)
    with Image.open(SAMPLE_BANNER) as im:
        im.convert("RGB").crop((30, 15, 1020, 440)).save(
            album_dir / "03_chor_rechts.jpg", "JPEG", quality=85
        )

    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    peri_tag.photopath = str(album_dir)
    admin_m: Member = soc_world["admin"]     # Tenor
    clara: Member = soc_world["member"]      # Sopran
    verein_m: Member = soc_world["verein"]   # Alt
    if verein_m not in peri_tag.members:
        peri_tag.members.append(verein_m)
    db_session.commit()

    list(
        scan_tag_photos(
            db_session,
            peri_tag,
            thumb_root=spool / "thumb",
            mid_root=spool / "mid",
            tile_root=spool / "tiles",
        )
    )
    db_session.commit()

    p1 = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "01_chor_gesamt.jpg"
        )
    )
    p2 = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "02_chor_ausschnitt.jpg"
        )
    )
    p3 = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "03_chor_rechts.jpg"
        )
    )
    assert p1 is not None and p2 is not None and p3 is not None

    # p1 has:
    # - f_admin_fixed: admin_m confirmed by admin_m (frozen!)
    # - f_clara_auto: clara auto-matched (unfixed: confirmed_by_id is None)
    # - f_unmatched: unassigned box (must stay hidden on read-only concert photo view!)
    f_admin_fixed = PhotoFace(
        photo_id=p1.id,
        left=120,
        top=100,
        width=60,
        height=60,
        det_score=0.95,
        member_id=admin_m.id,
        confirmed_by_id=admin_m.id,
    )
    f_clara_auto = PhotoFace(
        photo_id=p1.id,
        left=320,
        top=100,
        width=60,
        height=60,
        det_score=0.89,
        member_id=clara.id,
        confirmed_by_id=None,
        match_score=0.74,
    )
    f_unmatched = PhotoFace(
        photo_id=p1.id,
        left=520,
        top=100,
        width=60,
        height=60,
        det_score=0.84,
        member_id=None,
    )
    # p2 and p3 each have one auto-matched box for clara (1 per photo!) to test not_me & discard
    f_clara_p2_a = PhotoFace(
        photo_id=p2.id,
        left=150,
        top=110,
        width=64,
        height=64,
        det_score=0.91,
        member_id=clara.id,
        match_score=0.77,
    )
    f_clara_p2_b = PhotoFace(
        photo_id=p3.id,
        left=350,
        top=110,
        width=64,
        height=64,
        det_score=0.81,
        member_id=clara.id,
        match_score=0.61,
    )
    db_session.add_all(
        [f_admin_fixed, f_clara_auto, f_unmatched, f_clara_p2_a, f_clara_p2_b]
    )
    db_session.commit()

    app = make_app(
        ADMIN_ONLY_LOGIN=False,
        PHOTO_PATH=photo_root,
        THUMB_PATH=spool / "thumb",
        MID_PATH=spool / "mid",
        TILE_PATH=spool / "tiles",
    )
    with app.app_context():
        refresh_avatars_for_members(db_session, [admin_m.id, clara.id])
        db_session.commit()

    client_clara = app.test_client()
    client_verein = app.test_client()
    set_auth_cookie(app, client_clara, clara)
    set_auth_cookie(app, client_verein, verein_m)

    # 1. Privacy technical notes & separate Who-is-Who FAQ render cleanly
    r_priv = client_clara.get("/member/privacy.html")
    assert r_priv.status_code == 200
    assert "ausschließlich zur Anzeige" in r_priv.get_data(as_text=True)

    r_faq = client_clara.get("/member/whoiswho-faq.html")
    assert r_faq.status_code == 200
    assert "nicht zum Verbessern des Matching-Prozesses" in r_faq.get_data(
        as_text=True
    )

    # 2. Who-is-Who Search by project & voice group on /member/photos.html
    r_search_sopran = client_clara.get(
        "/member/photos.html?project=nachtliedperi&voice=Sopran"
    )
    assert r_search_sopran.status_code == 200
    html_sopran = r_search_sopran.get_data(as_text=True)
    assert f"{clara.firstname} {clara.lastname}" in html_sopran
    assert f"{admin_m.firstname} {admin_m.lastname}" not in html_sopran

    # Avatar endpoint returns 256x256 JPEG for clara, placeholder SVG for verein_m (no photo yet)
    r_av_clara = client_clara.get(f"/member/whoiswho/avatar/{clara.id}")
    assert r_av_clara.status_code == 200
    assert r_av_clara.mimetype == "image/jpeg"
    r_av_verein = client_clara.get(f"/member/whoiswho/avatar/{verein_m.id}")
    assert r_av_verein.status_code == 200
    assert r_av_verein.mimetype == "image/svg+xml"

    # Face crop endpoint restricted to own faces (403 for admin's face)
    assert (
        client_clara.get(f"/member/whoiswho/face/{f_clara_auto.id}/crop.jpg").status_code
        == 200
    )
    assert (
        client_clara.get(f"/member/whoiswho/face/{f_admin_fixed.id}/crop.jpg").status_code
        == 403
    )

    # 3. Default read-only concert photo view hides unmatched boxes (shows only 2 matched names)
    r_p1_json = client_clara.get(
        "/member/photos/nachtliedperi/index.html?photo=01_chor_gesamt.jpg&json=1"
    )
    assert r_p1_json.status_code == 200
    p1_j = r_p1_json.get_json()
    assert [lbl["text"] for lbl in p1_j["labels"]] == [
        f"{admin_m.firstname} {admin_m.lastname}",
        f"{clara.firstname} {clara.lastname}",
    ]
    assert p1_j["collab"]["available"] is True
    assert p1_j["collab"]["unmatchedCount"] == 1
    assert p1_j["collab"]["unfixedCount"] == 1

    # 4. Own crop actions: confirm ("Das bin ich"), set_avatar, not_me, discard, custom upload & reset
    client_clara.post(
        f"/member/whoiswho/face/{f_clara_auto.id}/action",
        data={"action": "confirm"},
    )
    db_session.expire_all()
    assert db_session.get(PhotoFace, f_clara_auto.id).confirmed_by_id == clara.id

    client_clara.post(
        f"/member/whoiswho/face/{f_clara_p2_a.id}/action",
        data={"action": "not_me"},
    )
    db_session.expire_all()
    assert db_session.get(PhotoFace, f_clara_p2_a.id).member_id is None
    assert (
        db_session.get(PhotoFaceExclusion, (f_clara_p2_a.id, clara.id)) is not None
    )

    client_clara.post(
        f"/member/whoiswho/face/{f_clara_p2_b.id}/action",
        data={"action": "discard"},
    )
    db_session.expire_all()
    assert db_session.get(PhotoFace, f_clara_p2_b.id).discarded is True

    # Custom display-only avatar upload (resized to 256x256 JPEG, zero vector stored)
    custom_buf = io.BytesIO()
    Image.new("RGB", (400, 300), (40, 90, 160)).save(custom_buf, format="PNG")
    custom_buf.seek(0)
    r_up = client_clara.post(
        "/member/whoiswho/avatar/upload",
        data={"avatar_file": (custom_buf, "portrait.png")},
        content_type="multipart/form-data",
    )
    assert r_up.status_code == 302
    db_session.expire_all()
    pref_up = db_session.get(MemberWhoiswho, clara.id)
    assert pref_up is not None and pref_up.avatar_source == "upload"
    with Image.open(io.BytesIO(pref_up.avatar_jpeg)) as up_im:
        assert up_im.size == (256, 256)

    # 5. Reciprocal opt-out toggle: Clara turns Who-is-Who OFF
    client_clara.post("/member/whoiswho/toggle", data={"enabled": "0"})
    r_clara_off = client_clara.get("/member/photos.html")
    assert "Who-is-Who ist für Dich deaktiviert." in r_clara_off.get_data(
        as_text=True
    )
    assert client_clara.get(f"/member/whoiswho/avatar/{admin_m.id}").status_code == 403
    # Concert photo view shows 0 labels to opted-out Clara!
    assert (
        client_clara.get(
            "/member/photos/nachtliedperi/index.html?photo=01_chor_gesamt.jpg&json=1"
        ).get_json()["labels"]
        == []
    )
    # Meanwhile, for Verein member (Who-is-Who ON), Clara's NAME remains in project list,
    # her avatar falls back to SVG placeholder, and her label disappears from concert photo!
    r_verein_all = client_verein.get("/member/photos.html?project=nachtliedperi")
    assert f"{clara.firstname} {clara.lastname}" in r_verein_all.get_data(
        as_text=True
    )
    assert (
        client_verein.get(f"/member/whoiswho/avatar/{clara.id}").mimetype
        == "image/svg+xml"
    )
    assert [
        l["text"]
        for l in client_verein.get(
            "/member/photos/nachtliedperi/index.html?photo=01_chor_gesamt.jpg&json=1"
        ).get_json()["labels"]
    ] == [f"{admin_m.firstname} {admin_m.lastname}"]

    # Clara turns Who-is-Who back ON and resets avatar back to concert crop
    client_clara.post("/member/whoiswho/toggle", data={"enabled": "1"})
    client_clara.post("/member/whoiswho/avatar/reset")
    db_session.expire_all()
    assert db_session.get(MemberWhoiswho, clara.id).avatar_source == "auto"

    # 6. Collaborative 5-minute exclusive photo lock
    r_lock_a = client_clara.post(
        "/member/photos/nachtliedperi/collab/lock.json",
        json={"photo_name": "01_chor_gesamt.jpg"},
    )
    assert r_lock_a.status_code == 200
    assert r_lock_a.get_json()["remaining_seconds"] > 290

    # Concurrent attempt by verein_m is blocked with HTTP 409 naming Clara!
    r_lock_b = client_verein.post(
        "/member/photos/nachtliedperi/collab/lock.json",
        json={"photo_name": "01_chor_gesamt.jpg"},
    )
    assert r_lock_b.status_code == 409
    assert f"{clara.firstname} {clara.lastname}" in r_lock_b.get_json()["error"]

    # Clara cannot overwrite already-fixed f_admin_fixed (403)
    r_overwrite_fixed = client_clara.post(
        "/member/photos/nachtliedperi/collab/assign.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "face_id": f_admin_fixed.id,
            "action": "assign",
            "member_id": verein_m.id,
        },
    )
    assert r_overwrite_fixed.status_code == 403

    # Clara fills unmatched box with verein_m -> succeeds, freezes confirmed_by_id = clara.id, resets timer!
    r_assign_unmatched = client_clara.post(
        "/member/photos/nachtliedperi/collab/assign.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "face_id": f_unmatched.id,
            "action": "assign",
            "member_id": verein_m.id,
        },
    )
    assert r_assign_unmatched.status_code == 200
    assert len(r_assign_unmatched.get_json()["labels"]) == 3

    # Clara clicks Fertig (releases lock) -> verein_m can immediately acquire the lock!
    assert (
        client_clara.post(
            "/member/photos/nachtliedperi/collab/release.json",
            json={"photo_name": "01_chor_gesamt.jpg"},
        ).status_code
        == 200
    )
    assert (
        client_verein.post(
            "/member/photos/nachtliedperi/collab/lock.json",
            json={"photo_name": "01_chor_gesamt.jpg"},
        ).status_code
        == 200
    )


def test_admin_photo_navigation_skip_participants_and_tile_key_cache(
    make_app,
    db_session: Session,
    soc_world: dict,
    tmp_path: Path,
) -> None:
    photo_root = tmp_path / "photos"
    album_dir = photo_root / "20261120_peri"
    spool = tmp_path / "spool"
    _prepare_distinct_photos_from_banner(album_dir)

    peri_tag = soc_world["tags"]["nachtliedperi"]
    peri_tag.photopath = str(album_dir)
    db_session.commit()

    list(
        scan_tag_photos(
            db_session,
            peri_tag,
            thumb_root=spool / "thumb",
            mid_root=spool / "mid",
            tile_root=spool / "tiles",
        )
    )
    db_session.commit()

    p1 = db_session.scalar(
        select(Photo).where(
            Photo.tag_id == peri_tag.id, Photo.name == "01_chor_gesamt.jpg"
        )
    )
    assert p1 is not None

    app = make_app(
        PHOTO_PATH=photo_root,
        THUMB_PATH=spool / "thumb",
        MID_PATH=spool / "mid",
        TILE_PATH=spool / "tiles",
    )
    client = app.test_client()
    set_auth_cookie(app, client, soc_world["admin"])

    r_full = client.get(
        "/member/admin/photos/nachtliedperi/index.html?photo=01_chor_gesamt.jpg&json=1"
    )
    assert r_full.status_code == 200
    full_json = r_full.get_json()
    assert isinstance(full_json.get("participants"), list)
    assert len(full_json["participants"]) >= 2
    voices = {p["name"]: p["voice"] for p in full_json["participants"]}
    assert voices.get("Clara Sängerin") == "Sopran"

    second_name = full_json["nextPhoto"]["name"]
    r_skip = client.get(
        f"/member/admin/photos/nachtliedperi/index.html?photo={second_name}&json=1&skip_participants=1"
    )
    assert r_skip.status_code == 200
    skip_json = r_skip.get_json()
    assert "participants" not in skip_json
    assert skip_json["name"] == second_name

    r_tile = client.get(
        f"/member/photos/nachtliedperi/tiles/{p1.hash}/0/0_0.jpg"
    )
    assert r_tile.status_code == 200
    assert f"tile-{p1.hash}-0-0-0" in (r_tile.headers.get("ETag") or "")
    assert ("soc", "nachtliedperi", p1.hash) in app.extensions[
        "verified_photo_tile_keys"
    ]

    from socmanager.helpers.faces import get_default_face_engine

    with app.app_context():
        eng_a = get_default_face_engine()
        eng_b = get_default_face_engine()
        assert eng_a is eng_b
        assert eng_a._rec_sess is None

    # Verify NDJSON streaming progress response on detect-photo.json (prevents Nginx HTTP 504 timeouts)
    import json as json_mod

    stream_engine = SyntheticThresholdFaceEngine()
    app.extensions["face_engine"] = stream_engine
    tilted_poly = [[10, 15], [1400, 40], [1380, 325], [0, 305]]
    r_stream = client.post(
        "/member/admin/photos/nachtliedperi/detect-photo.json",
        json={
            "photo_name": "01_chor_gesamt.jpg",
            "polygon": tilted_poly,
            "threshold": 0.55,
            "stream": True,
        },
    )
    assert r_stream.status_code == 200
    assert "application/x-ndjson" in (r_stream.headers.get("Content-Type") or "")
    assert r_stream.headers.get("X-Accel-Buffering") == "no"
    lines = [
        json_mod.loads(ln)
        for ln in r_stream.get_data(as_text=True).splitlines()
        if ln.strip()
    ]
    progress_events = [ev for ev in lines if ev.get("type") == "progress"]
    result_events = [ev for ev in lines if ev.get("type") == "result"]
    assert len(progress_events) >= 2
    assert progress_events[0]["done"] == 0
    assert progress_events[-1]["done"] == progress_events[-1]["total"]
    assert len(result_events) == 1
    assert result_events[0]["ok"] is True
    assert result_events[0]["saved"] is True
    assert [f["left"] for f in result_events[0]["faces"]] == [220, 680]

