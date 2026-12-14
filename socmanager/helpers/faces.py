"""Ephemeral Chorbereich polygon geometry and multi-scale local ONNX face detection."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import importlib.util
import json
import math
from pathlib import Path
import struct
from typing import Protocol

import click
from flask import Flask, current_app
from PIL import Image, ImageOps
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..db import get_engine
from ..models import (
    Instance,
    Member,
    MemberWhoiswho,
    Photo,
    PhotoEditLock,
    PhotoFace,
    Tag,
)
from .photos import MAX_PHOTO_PIXELS

DEFAULT_DET_THRESHOLD = 0.35
MIN_DET_THRESHOLD = 0.10
MAX_DET_THRESHOLD = 0.85


@dataclass(slots=True)
class DetectedFace:
    left: int
    top: int
    width: int
    height: int
    score: float = 1.0
    landmarks: list[tuple[float, float]] | None = None


class FaceEngine(Protocol):
    """Pluggable local face detector and 512-D embedding extractor."""

    model_name: str

    def status(self) -> tuple[bool, str]: ...

    def detect_in_rgb(
        self,
        rgb_crop: Image.Image,
        *,
        det_thresh: float | None = None,
    ) -> list[DetectedFace]: ...

    def extract_embedding(
        self,
        rgb_full: Image.Image,
        box: tuple[int, int, int, int],
        landmarks: list[tuple[float, float]] | None = None,
    ) -> bytes | None: ...


def clamp_det_threshold(
    raw_value: float | int | str | None,
    default: float = DEFAULT_DET_THRESHOLD,
) -> float:
    """Parse and clamp a face-detection confidence threshold into [MIN_DET_THRESHOLD, MAX_DET_THRESHOLD]."""
    if raw_value is None or raw_value == "":
        return round(float(default), 3)
    try:
        val = float(raw_value)
    except (TypeError, ValueError):
        return round(float(default), 3)
    if math.isnan(val) or math.isinf(val):
        return round(float(default), 3)
    return round(max(MIN_DET_THRESHOLD, min(MAX_DET_THRESHOLD, val)), 3)


def pack_embedding(values: Sequence[float]) -> bytes:
    """L2-normalize a float vector and pack as little-endian float32 bytes."""
    norm_sq = sum(float(v) * float(v) for v in values)
    if norm_sq <= 1e-12:
        raise ValueError("Cannot normalize zero-length embedding vector.")
    inv = 1.0 / math.sqrt(norm_sq)
    scaled = [float(v) * inv for v in values]
    return struct.pack(f"<{len(scaled)}f", *scaled)


def unpack_embedding(blob: bytes) -> tuple[float, ...]:
    """Unpack little-endian float32 bytes into a tuple of floats."""
    if not blob or len(blob) % 4 != 0:
        raise ValueError("Invalid float32 embedding byte length.")
    dim = len(blob) // 4
    return struct.unpack(f"<{dim}f", blob)


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two L2-normalized vectors of equal length."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return -1.0
    return sum(a * b for a, b in zip(vec_a, vec_b))


def box_iou(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
) -> float:
    """Return Intersection-over-Union of two (left, top, width, height) boxes."""
    ax0, ay0, aw, ah = box_a
    bx0, by0, bw, bh = box_b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ax1, ay1 = ax0 + aw, ay0 + ah
    bx1, by1 = bx0 + bw, by0 + bh
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def box_min_containment(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
) -> float:
    """Return intersection / min(area_a, area_b) to suppress partial edge-clipped duplicates."""
    ax0, ay0, aw, ah = box_a
    bx0, by0, bw, bh = box_b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax0 + aw, bx0 + bw)
    iy1 = min(ay0 + ah, by0 + bh)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    smaller = min(aw * ah, bw * bh)
    return inter / smaller if smaller > 0 else 0.0


def boxes_overlap(
    box_a: tuple[int | float, int | float, int | float, int | float],
    box_b: tuple[int | float, int | float, int | float, int | float],
) -> bool:
    """Return True if two (left, top, width, height) rectangles share a strictly positive area."""
    ax0, ay0, aw, ah = box_a
    bx0, by0, bw, bh = box_b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return False
    return min(ax0 + aw, bx0 + bw) > max(ax0, bx0) and min(ay0 + ah, by0 + bh) > max(ay0, by0)


def find_overlapping_indices(
    boxes: Sequence[tuple[int | float, int | float, int | float, int | float]],
) -> set[int]:
    """Return indices of all rectangles that overlap at least one other rectangle in boxes."""
    overlapping: set[int] = set()
    n = len(boxes)
    for i in range(n):
        bi = boxes[i]
        for j in range(i + 1, n):
            if boxes_overlap(bi, boxes[j]):
                overlapping.add(i)
                overlapping.add(j)
    return overlapping


def full_photo_polygon(photo: Photo) -> list[list[int]]:
    """Return default 4-corner full-image Chorbereich polygon [[0,0], [W,0], [W,H], [0,H]]."""
    return [
        [0, 0],
        [int(photo.width), 0],
        [int(photo.width), int(photo.height)],
        [0, int(photo.height)],
    ]


def normalize_polygon_points(
    raw_points: Sequence[Sequence[int | float]],
    max_width: int,
    max_height: int,
) -> list[list[int]]:
    """Clamp and deduplicate polygon vertices to integer pixel coordinates within [0..max_width] x [0..max_height]."""
    cleaned: list[list[int]] = []
    for pt in raw_points:
        if len(pt) < 2:
            continue
        px = max(0, min(int(max_width), int(round(float(pt[0])))))
        py = max(0, min(int(max_height), int(round(float(pt[1])))))
        if not cleaned or cleaned[-1] != [px, py]:
            cleaned.append([px, py])
    if len(cleaned) > 1 and cleaned[0] == cleaned[-1]:
        cleaned.pop()
    return cleaned


def point_in_polygon(
    px: float,
    py: float,
    poly: Sequence[tuple[int | float, int | float]],
) -> bool:
    """Return True if point (px, py) lies inside or on the boundary of polygon poly (even-odd ray casting)."""
    n = len(poly)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(poly[i][0]), float(poly[i][1])
        xj, yj = float(poly[j][0]), float(poly[j][1])
        if abs(py - yi) < 1e-6 and abs(py - yj) < 1e-6:
            if min(xi, xj) - 1e-6 <= px <= max(xi, xj) + 1e-6:
                return True
        if (yi > py) != (yj > py):
            x_intersect = (xj - xi) * (py - yi) / (yj - yi) + xi
            if abs(px - x_intersect) < 1e-6:
                return True
            if px < x_intersect:
                inside = not inside
        j = i
    return inside


def _segments_intersect(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
) -> bool:
    def _ccw(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    d1 = _ccw(ax, ay, bx, by, cx, cy)
    d2 = _ccw(ax, ay, bx, by, dx, dy)
    d3 = _ccw(cx, cy, dx, dy, ax, ay)
    d4 = _ccw(cx, cy, dx, dy, bx, by)
    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and (
        (d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)
    ):
        return True
    return False


def polygon_intersects_rect(
    poly: Sequence[tuple[int | float, int | float]],
    x0: float,
    y0: float,
    x1: float,
    y1: float,
) -> bool:
    """Return True if polygon poly overlaps axis-aligned rectangle [x0..x1] x [y0..y1]."""
    if not poly or x1 <= x0 or y1 <= y0:
        return False
    for px, py in poly:
        if x0 <= px <= x1 and y0 <= py <= y1:
            return True
    for rx, ry in (
        (x0, y0),
        (x1, y0),
        (x1, y1),
        (x0, y1),
        ((x0 + x1) * 0.5, (y0 + y1) * 0.5),
    ):
        if point_in_polygon(rx, ry, poly):
            return True
    rect_edges = (
        (x0, y0, x1, y0),
        (x1, y0, x1, y1),
        (x1, y1, x0, y1),
        (x0, y1, x0, y0),
    )
    n = len(poly)
    for i in range(n):
        ax, ay = float(poly[i][0]), float(poly[i][1])
        bx, by = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        for cx, cy, dx, dy in rect_edges:
            if _segments_intersect(ax, ay, bx, by, cx, cy, dx, dy):
                return True
    return False


def is_box_in_polygon(
    box: tuple[float, float, float, float],
    poly: Sequence[tuple[int | float, int | float]],
) -> bool:
    """Return True if the center of (left, top, width, height) lies inside poly."""
    bx, by, bw, bh = box
    return point_in_polygon(bx + bw * 0.5, by + bh * 0.5, poly)


def polygon_bounding_box(
    photo: Photo,
    poly: Sequence[tuple[int, int]],
) -> tuple[int, int, int, int]:
    """Return clamped (left, top, width, height) bounding box of polygon poly within photo."""
    xs = [pt[0] for pt in poly]
    ys = [pt[1] for pt in poly]
    x0 = max(0, min(photo.width - 1, min(xs)))
    y0 = max(0, min(photo.height - 1, min(ys)))
    x1 = max(x0 + 1, min(photo.width, max(xs)))
    y1 = max(y0 + 1, min(photo.height, max(ys)))
    return (x0, y0, x1 - x0, y1 - y0)


def plan_detection_windows(
    roi: tuple[int, int, int, int],
    *,
    window_sizes: Sequence[int] = (1280, 640),
    overlap: float = 0.25,
    poly: Sequence[tuple[int, int]] | None = None,
) -> list[tuple[int, int, int, int]]:
    """Plan whole-ROI pass plus multi-scale overlapping windows (including native 1:1 640px windows)."""
    rx, ry, rw, rh = roi
    windows: list[tuple[int, int, int, int]] = [(rx, ry, rw, rh)]
    seen = set(windows)

    for wsize in window_sizes:
        if rw <= int(wsize * 1.15) and rh <= int(wsize * 1.15):
            continue
        win_w = min(rw, int(wsize))
        win_h = min(rh, int(wsize))
        stride_x = max(1, int(round(win_w * (1.0 - overlap))))
        stride_y = max(1, int(round(win_h * (1.0 - overlap))))

        xs: list[int] = []
        x = rx
        while x + win_w < rx + rw:
            xs.append(x)
            x += stride_x
        xs.append(rx + rw - win_w)

        ys: list[int] = []
        y = ry
        while y + win_h < ry + rh:
            ys.append(y)
            y += stride_y
        ys.append(ry + rh - win_h)

        for wy in ys:
            for wx in xs:
                cand = (wx, wy, win_w, win_h)
                if cand in seen:
                    continue
                if poly is not None and not polygon_intersects_rect(
                    poly, wx, wy, wx + win_w, wy + win_h
                ):
                    continue
                seen.add(cand)
                windows.append(cand)
    return windows


def nms_detections(
    detections: Sequence[DetectedFace],
    *,
    iou_threshold: float = 0.42,
    containment_threshold: float = 0.78,
) -> list[DetectedFace]:
    """Greedy score-sorted Non-Maximum Suppression deduplicating overlapping multi-scale hits."""
    ordered = sorted(
        detections,
        key=lambda d: (d.score, d.width * d.height),
        reverse=True,
    )
    kept: list[DetectedFace] = []
    for cand in ordered:
        c_box = (
            float(cand.left),
            float(cand.top),
            float(cand.width),
            float(cand.height),
        )
        duplicate = False
        for prev in kept:
            p_box = (
                float(prev.left),
                float(prev.top),
                float(prev.width),
                float(prev.height),
            )
            if (
                box_iou(c_box, p_box) >= iou_threshold
                or box_min_containment(c_box, p_box) >= containment_threshold
            ):
                duplicate = True
                break
        if not duplicate:
            kept.append(cand)
    return kept


def _open_photo_rgb_matching_db(photo: Photo, source_path: Path) -> Image.Image:
    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_PHOTO_PIXELS
    try:
        with Image.open(source_path) as raw_im:
            raw_size = raw_im.size
            transposed = ImageOps.exif_transpose(raw_im)
            if (
                raw_size == (photo.width, photo.height)
                and transposed.size != (photo.width, photo.height)
            ):
                chosen = raw_im
            else:
                chosen = transposed
            return chosen.convert("RGB") if chosen.mode != "RGB" else chosen.copy()
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max


def extract_aligned_embedding_for_box(
    rgb: Image.Image,
    face: PhotoFace,
    engine: FaceEngine,
) -> bytes | None:
    """Extract 512-D embedding for a manually drawn box, snapping to 5 landmarks when detectable."""
    lm = (
        [tuple(pt) for pt in json.loads(face.landmarks)]
        if face.landmarks
        else None
    )
    box = (face.left, face.top, face.width, face.height)

    if lm is None:
        cx = face.left + face.width * 0.5
        cy = face.top + face.height * 0.5
        pad = max(32.0, max(face.width, face.height) * 1.35)
        px0 = max(0, int(round(cx - pad)))
        py0 = max(0, int(round(cy - pad)))
        px1 = min(rgb.width, int(round(cx + pad)))
        py1 = min(rgb.height, int(round(cy + pad)))
        if px1 - px0 >= 16 and py1 - py0 >= 16:
            sub = rgb.crop((px0, py0, px1, py1))
            try:
                dets = engine.detect_in_rgb(sub, det_thresh=0.15)
            except Exception:
                dets = []
            finally:
                sub.close()

            best_det: DetectedFace | None = None
            best_score = -1.0
            f_box = (
                float(face.left),
                float(face.top),
                float(face.width),
                float(face.height),
            )
            for d in dets:
                gx, gy = px0 + d.left, py0 + d.top
                gcx, gcy = gx + d.width * 0.5, gy + d.height * 0.5
                iou = box_iou(
                    f_box, (float(gx), float(gy), float(d.width), float(d.height))
                )
                center_inside = (
                    face.left <= gcx <= face.left + face.width
                    and face.top <= gcy <= face.top + face.height
                )
                if iou >= 0.15 or center_inside:
                    rank = iou + (0.5 if center_inside else 0.0)
                    if rank > best_score:
                        best_score = rank
                        best_det = d
            if best_det is not None and best_det.landmarks:
                lm = [(px0 + lx, py0 + ly) for lx, ly in best_det.landmarks]
                face.landmarks = json.dumps(lm)

    return engine.extract_embedding(rgb, box, lm)  # type: ignore[arg-type]


def scan_photo_faces(
    session: Session,
    photo: Photo,
    engine: FaceEngine,
    *,
    polygon: Sequence[tuple[int, int]],
    det_thresh: float = DEFAULT_DET_THRESHOLD,
    window_sizes: Sequence[int] = (1280, 640),
) -> dict:
    """Detect faces inside polygon at det_thresh; persist directly only if all boxes are overlap-free."""
    threshold_used = clamp_det_threshold(det_thresh)
    if len(polygon) < 3:
        return {
            "status": "invalid_polygon",
            "saved": False,
            "detected_boxes": 0,
            "overlap_count": 0,
            "det_thresh": threshold_used,
        }

    raw_photopath = (photo.tag.photopath or "").strip() if photo.tag else ""
    src_path = Path(raw_photopath) / photo.name if raw_photopath else None
    if src_path is None or not src_path.is_file():
        return {
            "status": "missing_file",
            "saved": False,
            "detected_boxes": 0,
            "overlap_count": 0,
            "det_thresh": threshold_used,
        }

    rgb = _open_photo_rgb_matching_db(photo, src_path)
    try:
        roi_bbox = polygon_bounding_box(photo, polygon)
        windows = plan_detection_windows(
            roi_bbox,
            window_sizes=window_sizes,
            poly=polygon,
        )
        raw_detections: list[DetectedFace] = []
        for wx, wy, ww, wh in windows:
            crop = rgb.crop((wx, wy, wx + ww, wy + wh))
            try:
                sub_dets = engine.detect_in_rgb(crop, det_thresh=threshold_used)
            finally:
                crop.close()
            for d in sub_dets:
                if d.score < threshold_used:
                    continue
                gx = max(0, min(photo.width - 4, wx + d.left))
                gy = max(0, min(photo.height - 4, wy + d.top))
                gw = max(4, min(photo.width - gx, d.width))
                gh = max(4, min(photo.height - gy, d.height))
                if not is_box_in_polygon(
                    (float(gx), float(gy), float(gw), float(gh)), polygon
                ):
                    continue
                glms = (
                    [(wx + px, wy + py) for px, py in d.landmarks]
                    if d.landmarks
                    else None
                )
                raw_detections.append(
                    DetectedFace(
                        left=gx,
                        top=gy,
                        width=gw,
                        height=gh,
                        score=d.score,
                        landmarks=glms,
                    )
                )

        merged = sorted(
            nms_detections(raw_detections),
            key=lambda d: (d.left, d.top),
        )
        merged_boxes = [(d.left, d.top, d.width, d.height) for d in merged]
        overlap_idxs = find_overlapping_indices(merged_boxes)

        # Cache prior embeddings in memory before clearing so threshold tuning reuses unchanged vectors
        reusable_cache: list[tuple[tuple[float, float, float, float], bytes]] = [
            (
                (float(pf.left), float(pf.top), float(pf.width), float(pf.height)),
                pf.embedding,
            )
            for pf in photo.faces
            if pf.embedding is not None
        ]
        for pf in list(photo.faces):
            session.delete(pf)
            photo.faces.remove(pf)
        session.flush()

        if overlap_idxs:
            draft_faces = [
                {
                    "id": -(idx + 1),
                    "left": det.left,
                    "top": det.top,
                    "width": det.width,
                    "height": det.height,
                    "det_score": round(float(det.score), 3),
                    "landmarks": det.landmarks,
                    "overlaps": idx in overlap_idxs,
                    "draft": True,
                }
                for idx, det in enumerate(merged)
            ]
            return {
                "status": "overlap_conflict",
                "saved": False,
                "detected_boxes": len(merged),
                "overlap_count": len(overlap_idxs),
                "det_thresh": threshold_used,
                "draft_faces": draft_faces,
            }

        detected_count = 0
        for det in merged:
            d_box = (
                float(det.left),
                float(det.top),
                float(det.width),
                float(det.height),
            )
            reused_emb: bytes | None = None
            best_iou = 0.80
            for c_box, c_emb in reusable_cache:
                iou = box_iou(d_box, c_box)
                if iou >= best_iou:
                    best_iou = iou
                    reused_emb = c_emb

            if reused_emb is not None:
                emb: bytes | None = reused_emb
            else:
                emb = engine.extract_embedding(
                    rgb,
                    (det.left, det.top, det.width, det.height),
                    det.landmarks,
                )

            new_face = PhotoFace(
                photo_id=photo.id,
                left=det.left,
                top=det.top,
                width=det.width,
                height=det.height,
                det_score=round(float(det.score), 4),
                landmarks=json.dumps(det.landmarks) if det.landmarks else None,
                embedding=emb,
            )
            session.add(new_face)
            photo.faces.append(new_face)
            detected_count += 1

        session.flush()
        return {
            "status": "ok",
            "saved": True,
            "detected_boxes": detected_count,
            "overlap_count": 0,
            "det_thresh": threshold_used,
        }
    finally:
        rgb.close()


def save_resolved_draft_faces(
    session: Session,
    photo: Photo,
    raw_faces: Sequence[dict],
    engine: FaceEngine,
) -> list[PhotoFace]:
    """Validate that raw_faces have zero overlaps, extract 512-D embeddings, and persist them onto photo."""
    parsed: list[tuple[int, int, int, int, float | None, list[tuple[float, float]] | None]] = []
    for item in raw_faces:
        rx = int(round(float(item["left"])))
        ry = int(round(float(item["top"])))
        rw = int(round(float(item["width"])))
        rh = int(round(float(item["height"])))
        x0 = max(0, min(photo.width - 4, rx))
        y0 = max(0, min(photo.height - 4, ry))
        w = max(4, min(photo.width - x0, rw))
        h = max(4, min(photo.height - y0, rh))
        raw_sc = item.get("det_score")
        sc = round(float(raw_sc), 4) if raw_sc is not None else None
        raw_lm = item.get("landmarks")
        lm: list[tuple[float, float]] | None = None
        if isinstance(raw_lm, list) and len(raw_lm) == 5:
            lm = [(float(pt[0]), float(pt[1])) for pt in raw_lm if len(pt) >= 2]
            if len(lm) != 5:
                lm = None
        parsed.append((x0, y0, w, h, sc, lm))

    overlaps = find_overlapping_indices([(x, y, w, h) for x, y, w, h, _, _ in parsed])
    if overlaps:
        raise ValueError(
            "Überlappende Gesichtsbereiche können nicht gespeichert werden."
        )

    for pf in list(photo.faces):
        session.delete(pf)
        photo.faces.remove(pf)
    session.flush()

    raw_photopath = (photo.tag.photopath or "").strip() if photo.tag else ""
    src_path = Path(raw_photopath) / photo.name if raw_photopath else None
    rgb: Image.Image | None = None
    if engine.status()[0] and src_path is not None and src_path.is_file():
        rgb = _open_photo_rgb_matching_db(photo, src_path)

    created: list[PhotoFace] = []
    try:
        for x0, y0, w, h, sc, lm in sorted(parsed, key=lambda t: (t[0], t[1])):
            face = PhotoFace(
                photo_id=photo.id,
                left=x0,
                top=y0,
                width=w,
                height=h,
                det_score=sc,
                landmarks=json.dumps(lm) if lm else None,
            )
            if rgb is not None:
                if lm is not None:
                    emb = engine.extract_embedding(rgb, (x0, y0, w, h), lm)
                else:
                    emb = extract_aligned_embedding_for_box(rgb, face, engine)
                if emb is not None:
                    face.embedding = emb
            session.add(face)
            photo.faces.append(face)
            created.append(face)
        session.flush()
    finally:
        if rgb is not None:
            rgb.close()

    return created


class OnnxScrfdArcFaceEngine:
    """Local CPU ONNX face detector (SCRFD det_10g.onnx) + 512-D recognizer (ArcFace w600k_r50.onnx)."""

    model_name = "scrfd10g_arcfacer50"
    DET_FILENAME = "det_10g.onnx"
    REC_FILENAME = "w600k_r50.onnx"

    # Standard ArcFace 112x112 5-keypoint template (left eye, right eye, nose, left mouth, right mouth)
    ARCFACE_SRC = (
        (38.2946, 51.6963),
        (73.5318, 51.5014),
        (56.0252, 71.7366),
        (41.5493, 92.3655),
        (70.7299, 92.2041),
    )

    def __init__(
        self,
        models_dir: Path,
        *,
        det_thresh: float = DEFAULT_DET_THRESHOLD,
    ) -> None:
        self.models_dir = Path(models_dir)
        self.det_thresh = clamp_det_threshold(det_thresh)
        self._det_sess = None
        self._rec_sess = None

    def status(self) -> tuple[bool, str]:
        if importlib.util.find_spec("numpy") is None:
            return (
                False,
                "Python-Paket „numpy“ ist noch nicht installiert (.venv/bin/pip install numpy onnxruntime).",
            )
        if importlib.util.find_spec("onnxruntime") is None:
            return (
                False,
                "Python-Paket „onnxruntime“ ist noch nicht installiert (.venv/bin/pip install numpy onnxruntime).",
            )
        det_path = self.models_dir / self.DET_FILENAME
        rec_path = self.models_dir / self.REC_FILENAME
        if not det_path.is_file() or not rec_path.is_file():
            return (
                False,
                f"Lokale ONNX-Modelldateien ({self.DET_FILENAME}, {self.REC_FILENAME}) fehlen unter {self.models_dir}.",
            )
        return (
            True,
            f"Lokale ONNX-Engine bereit ({self.DET_FILENAME} + {self.REC_FILENAME}).",
        )

    def _ensure_sessions(self) -> None:
        if self._det_sess is not None and self._rec_sess is not None:
            return
        import onnxruntime as ort  # type: ignore[import-not-found]

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        self._det_sess = ort.InferenceSession(
            str(self.models_dir / self.DET_FILENAME),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self._rec_sess = ort.InferenceSession(
            str(self.models_dir / self.REC_FILENAME),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )

    def detect_in_rgb(
        self,
        rgb_crop: Image.Image,
        *,
        det_thresh: float | None = None,
        input_size: int = 640,
    ) -> list[DetectedFace]:
        ok, msg = self.status()
        if not ok:
            raise RuntimeError(msg)
        self._ensure_sessions()
        assert self._det_sess is not None
        import numpy as np  # type: ignore[import-not-found]

        thresh = (
            self.det_thresh
            if det_thresh is None
            else clamp_det_threshold(det_thresh, default=self.det_thresh)
        )

        orig_w, orig_h = rgb_crop.size
        scale = min(input_size / max(1, orig_w), input_size / max(1, orig_h))
        new_w = max(1, int(round(orig_w * scale)))
        new_h = max(1, int(round(orig_h * scale)))

        resized = rgb_crop.resize((new_w, new_h), Image.Resampling.BILINEAR)
        canvas = Image.new("RGB", (input_size, input_size), (0, 0, 0))
        canvas.paste(resized, (0, 0))
        resized.close()

        arr = np.asarray(canvas, dtype=np.float32)
        canvas.close()
        blob = (arr - 127.5) / 128.0
        blob = np.transpose(blob, (2, 0, 1))[None, :, :, :]

        in_name = self._det_sess.get_inputs()[0].name
        outputs = self._det_sess.run(None, {in_name: blob})

        fmc = 3
        strides = (8, 16, 32)
        num_anchors = 2
        has_kps = len(outputs) >= 9
        results: list[DetectedFace] = []

        for idx, stride in enumerate(strides):
            scores = outputs[idx].reshape(-1)
            bbox_preds = outputs[idx + fmc].reshape(-1, 4) * stride
            kps_preds = (
                outputs[idx + fmc * 2].reshape(-1, 10) * stride
                if has_kps
                else None
            )

            feat_h = input_size // stride
            feat_w = input_size // stride
            gx, gy = np.meshgrid(np.arange(feat_w), np.arange(feat_h))
            centers = np.stack([gx, gy], axis=-1).reshape(-1, 2) * stride
            if num_anchors > 1:
                centers = np.repeat(centers, num_anchors, axis=0)

            keep = np.where(scores >= thresh)[0]
            for i in keep:
                cx, cy = float(centers[i, 0]), float(centers[i, 1])
                x0 = (cx - float(bbox_preds[i, 0])) / scale
                y0 = (cy - float(bbox_preds[i, 1])) / scale
                x1 = (cx + float(bbox_preds[i, 2])) / scale
                y1 = (cy + float(bbox_preds[i, 3])) / scale
                bw = x1 - x0
                bh = y1 - y0
                if bw < 10 or bh < 10:
                    continue
                lms = None
                if kps_preds is not None:
                    lms = [
                        (
                            (cx + float(kps_preds[i, 2 * k])) / scale,
                            (cy + float(kps_preds[i, 2 * k + 1])) / scale,
                        )
                        for k in range(5)
                    ]
                results.append(
                    DetectedFace(
                        left=int(round(x0)),
                        top=int(round(y0)),
                        width=int(round(bw)),
                        height=int(round(bh)),
                        score=float(scores[i]),
                        landmarks=lms,
                    )
                )

        return nms_detections(results)

    def _align_112(
        self,
        rgb_full: Image.Image,
        box: tuple[int, int, int, int],
        landmarks: list[tuple[float, float]] | None,
    ) -> Image.Image:
        import numpy as np  # type: ignore[import-not-found]

        if landmarks and len(landmarks) == 5:
            src = np.array(landmarks, dtype=np.float64)
            dst = np.array(self.ARCFACE_SRC, dtype=np.float64)
            dst_mean = dst.mean(axis=0)
            src_mean = src.mean(axis=0)
            dst_c = dst - dst_mean
            src_c = src - src_mean
            cov = (src_c.T @ dst_c) / 5.0
            u, s, vt = np.linalg.svd(cov)
            d = np.ones(2)
            if np.linalg.det(u) * np.linalg.det(vt) < 0:
                d[-1] = -1.0
            r = u @ np.diag(d) @ vt
            var_dst = (dst_c ** 2).sum() / 5.0
            scale = float((s * d).sum() / max(1e-9, var_dst))
            t = src_mean - scale * (r @ dst_mean)
            a, b = scale * r[0, 0], scale * r[0, 1]
            d_m, e = scale * r[1, 0], scale * r[1, 1]
            return rgb_full.transform(
                (112, 112),
                Image.Transform.AFFINE,
                (float(a), float(b), float(t[0]), float(d_m), float(e), float(t[1])),
                resample=Image.Resampling.BILINEAR,
            )

        bx, by, bw, bh = box
        cx = bx + bw * 0.5
        cy = by + bh * 0.5
        side = max(bw, bh) * 1.12
        half = side * 0.5
        crop = rgb_full.crop(
            (
                int(round(cx - half)),
                int(round(cy - half)),
                int(round(cx + half)),
                int(round(cy + half)),
            )
        )
        aligned = crop.resize((112, 112), Image.Resampling.BILINEAR)
        crop.close()
        return aligned

    def extract_embedding(
        self,
        rgb_full: Image.Image,
        box: tuple[int, int, int, int],
        landmarks: list[tuple[float, float]] | None = None,
    ) -> bytes | None:
        ok, _ = self.status()
        if not ok:
            return None
        self._ensure_sessions()
        assert self._rec_sess is not None
        import numpy as np  # type: ignore[import-not-found]

        aligned = self._align_112(rgb_full, box, landmarks)
        arr = np.asarray(aligned, dtype=np.float32)
        aligned.close()
        blob = (arr - 127.5) / 127.5
        blob = np.transpose(blob, (2, 0, 1))[None, :, :, :]

        in_name = self._rec_sess.get_inputs()[0].name
        vec = self._rec_sess.run(None, {in_name: blob})[0].reshape(-1)
        return pack_embedding([float(x) for x in vec])


def get_default_face_engine() -> OnnxScrfdArcFaceEngine:
    models_dir = Path(current_app.config["FACE_MODELS_PATH"])
    det_thresh = float(
        current_app.config.get("FACE_DET_THRESHOLD", DEFAULT_DET_THRESHOLD)
    )
    return OnnxScrfdArcFaceEngine(models_dir, det_thresh=det_thresh)


def reset_whoiswho_data(session: Session, instance_id: int) -> dict[str, int]:
    """Delete PhotoFace & PhotoEditLock rows and clear face-derived avatars (keeps custom uploads & legacy photo_label)."""
    photo_ids_subq = (
        select(Photo.id)
        .join(Tag, Photo.tag_id == Tag.id)
        .where(Tag.instance_id == instance_id)
    )
    member_ids_subq = select(Member.id).where(Member.instance_id == instance_id)

    for pref in session.scalars(
        select(MemberWhoiswho).where(MemberWhoiswho.member_id.in_(member_ids_subq))
    ).all():
        pref.avatar_face_id = None
        if pref.avatar_source != "upload":
            pref.avatar_source = "auto"
            pref.avatar_jpeg = None
            pref.avatar_sha256 = None

    session.execute(
        delete(PhotoEditLock).where(PhotoEditLock.photo_id.in_(photo_ids_subq))
    )
    del_faces = session.execute(
        delete(PhotoFace).where(PhotoFace.photo_id.in_(photo_ids_subq))
    ).rowcount
    session.flush()
    return {"deleted_faces": int(del_faces or 0)}


@click.command("reset-whoiswho")
def reset_whoiswho_command() -> None:
    """Wipe photo_face table for a clean fresh Who-is-Who start (keeps legacy photo_label)."""
    app = current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(app)
    factory = app.extensions["sqlalchemy_session_factory"]
    instance_name = str(app.config["INSTANCE_NAME"])
    with factory() as session:
        inst = session.scalar(select(Instance).where(Instance.name == instance_name))
        if inst is None:
            click.echo(f"Instanz {instance_name} nicht gefunden.")
            return
        stats = reset_whoiswho_data(session, inst.id)
        session.commit()
    click.echo(
        f"Zurückgesetzt: {stats['deleted_faces']} Gesichtsbereiche entfernt "
        "(Altbeschriftungen in photo_label bleiben erhalten)."
    )


def init_app(app: Flask) -> None:
    app.cli.add_command(reset_whoiswho_command)
