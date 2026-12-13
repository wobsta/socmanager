#!/usr/bin/env python3
"""Offline concert photo culling tool: pack 750px mids, build contact sheets, and review selection.

Usage:
  1. Pack raw folder:   .venv/bin/python scripts/photo_cull.py pack /path/to/fotos-all -o /tmp/mids.tar.gz
  2. Prepare sheets:    .venv/bin/python scripts/photo_cull.py prep /tmp/mids.tar.gz -d /tmp/cull_work
  3. Review in browser: .venv/bin/python scripts/photo_cull.py review /tmp/cull_work
"""

from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import sys
import tarfile
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

MAX_PHOTO_PIXELS = 500_000_000
SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png"}
VALID_CATEGORIES = {
    "chor",
    "panorama",
    "solisten_dirigent",
    "orchester",
    "impression",
}


def compute_md5(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.md5()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def open_transposed_rgb(path: Path) -> Image.Image:
    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_PHOTO_PIXELS
    try:
        with Image.open(path) as raw:
            transposed = ImageOps.exif_transpose(raw)
            return transposed.convert("RGB") if transposed.mode != "RGB" else transposed.copy()
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max


def compute_sharpness(rgb: Image.Image) -> float:
    gray = rgb.convert("L")
    lap = ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128)
    edges = gray.filter(lap)
    if edges.width > 4 and edges.height > 4:
        edges = edges.crop((1, 1, edges.width - 1, edges.height - 1))
    return round(float(ImageStat.Stat(edges).var[0]), 1)


def compute_thumb_vector(rgb: Image.Image) -> list[float]:
    small = rgb.resize((32, 24), Image.Resampling.BILINEAR)
    raw = list(small.tobytes())
    mean = sum(raw) / len(raw) if raw else 0.0
    centered = [float(x) - mean for x in raw]
    norm = math.sqrt(sum(v * v for v in centered))
    return [v / norm for v in centered] if norm > 1e-6 else [0.0] * len(raw)


def list_images(folder: Path) -> list[Path]:
    return [
        folder / name
        for name in sorted(os.listdir(folder))
        if not name.startswith(".")
        and (folder / name).is_file()
        and (folder / name).suffix.lower() in SUPPORTED_EXTENSIONS
    ]


def cmd_pack(args: argparse.Namespace) -> int:
    src_dir = Path(args.source_dir).expanduser().resolve()
    if not src_dir.is_dir():
        print(f"Error: directory not found: {src_dir}", file=sys.stderr)
        return 1

    images = list_images(src_dir)
    if not images:
        print(f"Error: no JPEG/PNG files found in {src_dir}", file=sys.stderr)
        return 1

    out_tar = Path(args.output).expanduser().resolve()
    out_tar.parent.mkdir(parents=True, exist_ok=True)

    manifest_lines: list[str] = []
    seen_hashes: set[str] = set()

    print(f"Packing {len(images)} photos from {src_dir} (750px JPEG) ...", flush=True)
    with tarfile.open(out_tar, "w:gz") as tf:
        for i, img_path in enumerate(images, start=1):
            md5_hex = compute_md5(img_path)
            manifest_lines.append(f"{img_path.name}\t{md5_hex}")

            if md5_hex not in seen_hashes:
                rgb = open_transposed_rgb(img_path)
                try:
                    rgb.thumbnail((750, 750), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    rgb.save(buf, format="JPEG", quality=85, optimize=True)
                    jpeg_bytes = buf.getvalue()
                finally:
                    rgb.close()

                ti = tarfile.TarInfo(name=f"mid/{md5_hex}.jpg")
                ti.size = len(jpeg_bytes)
                ti.mode = 0o644
                tf.addfile(ti, io.BytesIO(jpeg_bytes))
                seen_hashes.add(md5_hex)

            if i % 25 == 0 or i == len(images):
                print(f"  [{i}/{len(images)}]", flush=True)

        manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")
        ti_man = tarfile.TarInfo(name="manifest.tsv")
        ti_man.size = len(manifest_bytes)
        ti_man.mode = 0o644
        tf.addfile(ti_man, io.BytesIO(manifest_bytes))

    size_mb = out_tar.stat().st_size / (1024 * 1024)
    print(f"Done: {out_tar} ({size_mb:.1f} MB, {len(images)} photos).", flush=True)
    return 0


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            if not (member.isfile() or member.isdir()):
                continue
            target = (dest_resolved / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep):
                raise ValueError(f"Unsafe path in archive: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is not None:
                    target.write_bytes(extracted.read())


def cmd_prep(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir).expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    tar_path = Path(args.archive).expanduser().resolve()

    _safe_extract_tar(tar_path, work_dir)
    manifest_path = work_dir / "manifest.tsv"
    mid_dir = work_dir / "mid"
    sheets_dir = work_dir / "sheets"
    sheets_dir.mkdir(parents=True, exist_ok=True)

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
        font_sub = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 12)
    except OSError:
        font = ImageFont.load_default()
        font_sub = font

    photos = []
    prev_vec: list[float] | None = None
    burst_id = 0

    rows = [
        line.split("\t")
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for idx, (pname, phash) in enumerate(rows, start=1):
        img_path = mid_dir / f"{phash}.jpg"
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            sharp = compute_sharpness(rgb)
            vec = compute_thumb_vector(rgb)
            sim_prev = (
                round(sum(a * b for a, b in zip(vec, prev_vec)), 3)
                if prev_vec is not None
                else 0.0
            )
            if prev_vec is None or sim_prev < 0.86:
                burst_id += 1
            prev_vec = vec

        photos.append(
            {
                "idx": idx,
                "name": pname,
                "hash": phash,
                "mid_path": str(img_path),
                "width": w,
                "height": h,
                "sharpness": sharp,
                "sim_prev": sim_prev,
                "burst_id": burst_id,
            }
        )

    cols, per_sheet = 3, 12
    cell_w, cell_h, hdr_h = 480, 370, 44
    sheet_paths = []

    for s_idx, start in enumerate(range(0, len(photos), per_sheet), start=1):
        chunk = photos[start : start + per_sheet]
        rows_cnt = (len(chunk) + cols - 1) // cols
        canvas = Image.new("RGB", (cols * cell_w, rows_cnt * cell_h), (28, 30, 36))
        draw = ImageDraw.Draw(canvas)

        for c_i, m in enumerate(chunk):
            gx = (c_i % cols) * cell_w
            gy = (c_i // cols) * cell_h
            draw.rectangle(
                [gx + 3, gy + 3, gx + cell_w - 4, gy + cell_h - 4],
                outline=(75, 85, 99),
                width=1,
            )
            draw.text((gx + 10, gy + 6), f"#{m['idx']:03d}  {m['name']}", fill=(255, 255, 255), font=font)
            draw.text(
                (gx + 10, gy + 24),
                f"B{m['burst_id']:02d} (sim={m['sim_prev']:.2f}) | sharp={m['sharpness']:.0f}",
                fill=(203, 213, 225),
                font=font_sub,
            )
            with Image.open(m["mid_path"]) as im:
                thumb = im.convert("RGB")
                thumb.thumbnail((cell_w - 16, cell_h - hdr_h - 12), Image.Resampling.LANCZOS)
                tx = gx + (cell_w - thumb.width) // 2
                ty = gy + hdr_h + (cell_h - hdr_h - 6 - thumb.height) // 2
                canvas.paste(thumb, (tx, ty))

        sp = sheets_dir / f"sheet_{s_idx:02d}.jpg"
        canvas.save(sp, format="JPEG", quality=86)
        sheet_paths.append(str(sp))

    meta = {"total": len(photos), "sheets": sheet_paths, "photos": photos}
    (work_dir / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(
        f"Prepared {len(photos)} photos -> {len(sheet_paths)} contact sheets in {sheets_dir}",
        flush=True,
    )
    return 0


REVIEW_HTML = """<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>SOC Fotoalbum – Auswahl prüfen</title>
  <style>
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #f3f4f6; color: #111827; }
    header { position: sticky; top: 0; z-index: 20; background: #1e398f; color: #fff; padding: 10px 18px; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; box-shadow: 0 2px 8px rgba(0,0,0,.18); }
    .filters { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
    .flt-btn { border: 1px solid rgba(255,255,255,.4); background: transparent; color: #fff; padding: 4px 10px; border-radius: 5px; cursor: pointer; font-size: .82rem; }
    .flt-btn.active { background: #fff; color: #1e398f; font-weight: 700; }
    .export-link { background: #16a34a; color: #fff; text-decoration: none; padding: 5px 12px; border-radius: 6px; font-size: .84rem; font-weight: 600; }
    main { padding: 16px 18px 48px; max-width: 1680px; margin: 0 auto; }
    .stats-bar { background: #fff; border: 1px solid #d1d5db; border-radius: 8px; padding: 10px 14px; margin-bottom: 14px; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; font-size: .9rem; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 12px; }
    .card { background: #fff; border: 2px solid #d1d5db; border-radius: 8px; overflow: hidden; display: flex; flex-direction: column; }
    .card.is-keep { border-color: #16a34a; box-shadow: 0 1px 5px rgba(22,163,74,.16); }
    .card.is-drop { border-color: #cbd5e1; opacity: .6; background: #f8fafc; }
    .card.is-drop:hover { opacity: .95; }
    .img-wrap { background: #111827; height: 215px; display: flex; align-items: center; justify-content: center; cursor: zoom-in; position: relative; }
    .img-wrap img { max-width: 100%; max-height: 100%; object-fit: contain; }
    .idx-pill { position: absolute; top: 6px; left: 6px; background: rgba(0,0,0,.68); color: #fff; font-size: .74rem; padding: 2px 6px; border-radius: 4px; font-family: monospace; }
    .cat-pill { position: absolute; top: 6px; right: 6px; background: rgba(30,57,143,.88); color: #fff; font-size: .73rem; padding: 2px 7px; border-radius: 4px; }
    .body { padding: 8px 10px; display: flex; flex-direction: column; gap: 5px; flex: 1; justify-content: space-between; }
    .fname { font-family: monospace; font-weight: 700; font-size: .85rem; }
    .note { font-size: .8rem; color: #4b5563; line-height: 1.3; }
    .meta-line { font-size: .73rem; color: #6b7280; }
    .toggle-btn { width: 100%; padding: 5px 8px; border-radius: 5px; border: 1px solid; cursor: pointer; font-weight: 600; font-size: .82rem; margin-top: 4px; }
    .btn-keep { background: #16a34a; border-color: #15803d; color: #fff; }
    .btn-drop { background: #fff; border-color: #94a3b8; color: #334155; }
    #lightbox { position: fixed; inset: 0; background: rgba(0,0,0,.88); z-index: 50; display: none; flex-direction: column; align-items: center; justify-content: center; padding: 18px; color: #fff; }
    #lightbox.open { display: flex; }
    #lb-img { max-width: 92vw; max-height: 78vh; object-fit: contain; border-radius: 4px; background: #000; }
    #lb-bar { margin-top: 10px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: center; font-size: .9rem; }
  </style>
</head>
<body>
<header>
  <div><strong>SOC Fotoalbum – Auswahl prüfen</strong></div>
  <div class="filters">
    <button class="flt-btn active" data-filter="all">Alle Fotos</button>
    <button class="flt-btn" data-filter="keep">Nur Behalten</button>
    <button class="flt-btn" data-filter="drop">Nur Aussortiert</button>
    <a class="export-link" href="/copy_selected.sh" target="_blank">Kopier-Skript (copy_selected.sh)</a>
  </div>
</header>
<main>
  <div class="stats-bar" id="stats-bar">Lade …</div>
  <div class="grid" id="photo-grid"></div>
</main>
<div id="lightbox">
  <img id="lb-img" src="" alt="">
  <div id="lb-bar">
    <span id="lb-caption"></span>
    <button id="lb-toggle" class="toggle-btn" style="width:auto;padding:5px 14px;margin:0;"></button>
    <button onclick="closeLb()" style="padding:5px 12px;cursor:pointer;">Schließen (ESC)</button>
  </div>
  <div style="font-size:.76rem;color:#cbd5e1;margin-top:4px;">← / → blättern · Leertaste = umschalten · ESC = schließen</div>
</div>
<script>
const CAT_LABELS = {
  chor: "Chor (Who-is-Who)",
  panorama: "Panorama",
  solisten_dirigent: "Solisten / Dirigent",
  orchester: "Orchester",
  impression: "Impression"
};
let photos = [];
let currentFilter = "all";
let lbList = [];
let lbPos = -1;

async function loadAll() {
  photos = await (await fetch("/api/photos")).json();
  render();
}

async function togglePhoto(p) {
  const nextKeep = !p.keep;
  const resp = await fetch("/api/toggle", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ name: p.name, keep: nextKeep })
  });
  if (resp.ok) {
    p.keep = nextKeep;
    render();
    if (lbPos >= 0) updateLb();
  }
}

function render() {
  const kept = photos.filter(p => p.keep);
  const byCat = {};
  kept.forEach(p => { byCat[p.category] = (byCat[p.category] || 0) + 1; });
  const catSummary = Object.entries(CAT_LABELS)
    .filter(([k]) => byCat[k])
    .map(([k, lbl]) => `${lbl}: <b>${byCat[k]}</b>`)
    .join(" · ");

  document.getElementById("stats-bar").innerHTML =
    `<div><b>${kept.length} behalten</b> von ${photos.length} (${photos.length - kept.length} aussortiert)</div><div>${catSummary}</div>`;

  const visible = photos.filter(p => currentFilter === "keep" ? p.keep : (currentFilter === "drop" ? !p.keep : true));
  lbList = visible;
  const grid = document.getElementById("photo-grid");
  grid.innerHTML = "";
  visible.forEach((p, pos) => {
    const card = document.createElement("div");
    card.className = "card " + (p.keep ? "is-keep" : "is-drop");
    const iw = document.createElement("div");
    iw.className = "img-wrap";
    iw.onclick = () => { lbPos = pos; document.getElementById("lightbox").classList.add("open"); updateLb(); };
    iw.innerHTML = `
      <span class="idx-pill">#${String(p.idx).padStart(3, "0")}</span>
      <span class="cat-pill">${CAT_LABELS[p.category] || p.category}</span>
      <img src="/mid/${p.hash}.jpg" loading="lazy" alt="${p.name}">
    `;
    const bd = document.createElement("div");
    bd.className = "body";
    bd.innerHTML = `<div><div class="fname">${p.name}</div><div class="meta-line">Schärfe ${Math.round(p.sharpness)}</div><div class="note">${p.note || ""}</div></div>`;
    const tbtn = document.createElement("button");
    tbtn.className = "toggle-btn " + (p.keep ? "btn-keep" : "btn-drop");
    tbtn.textContent = p.keep ? "✓ Behalten" : "× Aussortiert";
    tbtn.onclick = () => togglePhoto(p);
    bd.appendChild(tbtn);
    card.appendChild(iw);
    card.appendChild(bd);
    grid.appendChild(card);
  });
}

function closeLb() { lbPos = -1; document.getElementById("lightbox").classList.remove("open"); }
function updateLb() {
  if (lbPos < 0 || lbPos >= lbList.length) return;
  const p = lbList[lbPos];
  document.getElementById("lb-img").src = `/mid/${p.hash}.jpg`;
  document.getElementById("lb-caption").textContent = `#${p.idx} ${p.name} — ${CAT_LABELS[p.category] || p.category} — ${p.note || ""}`;
  const btn = document.getElementById("lb-toggle");
  btn.className = "toggle-btn " + (p.keep ? "btn-keep" : "btn-drop");
  btn.textContent = p.keep ? "✓ Behalten" : "× Aussortiert";
  btn.onclick = () => togglePhoto(p);
}

document.querySelectorAll(".flt-btn").forEach(b => {
  b.onclick = () => {
    document.querySelectorAll(".flt-btn").forEach(x => x.classList.remove("active"));
    b.classList.add("active");
    currentFilter = b.dataset.filter;
    render();
  };
});

document.addEventListener("keydown", ev => {
  if (lbPos < 0) return;
  if (ev.key === "Escape") closeLb();
  else if (ev.key === "ArrowRight" && lbPos + 1 < lbList.length) { lbPos++; updateLb(); }
  else if (ev.key === "ArrowLeft" && lbPos > 0) { lbPos--; updateLb(); }
  else if (ev.key === " ") { ev.preventDefault(); togglePhoto(lbList[lbPos]); }
});

loadAll();
</script>
</body>
</html>
"""


def _load_merged(work_dir: Path) -> list[dict]:
    meta = json.loads((work_dir / "meta.json").read_text(encoding="utf-8"))
    sel_path = work_dir / "selection.json"
    by_name = {}
    if sel_path.is_file():
        for d in json.loads(sel_path.read_text(encoding="utf-8")).get("decisions", []):
            by_name[d["name"]] = d
    out = []
    for p in meta["photos"]:
        d = by_name.get(p["name"], {})
        cat = d.get("category", "impression")
        out.append(
            {
                "idx": p["idx"],
                "name": p["name"],
                "hash": p["hash"],
                "sharpness": p["sharpness"],
                "keep": bool(d.get("keep", False)),
                "category": cat if cat in VALID_CATEGORIES else "impression",
                "note": d.get("note", ""),
            }
        )
    return out


def cmd_review(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir).expanduser().resolve()
    mid_dir = work_dir / "mid"
    if not (work_dir / "meta.json").is_file() or not mid_dir.is_dir():
        print(f"Error: {work_dir} is not prepared yet (run 'prep' first).", file=sys.stderr)
        return 1

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *log_args) -> None:
            return

        def _send(self, code: int, ctype: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", REVIEW_HTML.encode("utf-8"))
                return
            if path == "/api/photos":
                payload = json.dumps(_load_merged(work_dir), ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", payload)
                return
            if path == "/copy_selected.sh":
                kept_names = [p["name"] for p in _load_merged(work_dir) if p["keep"]]
                lines = [
                    "#!/usr/bin/env bash",
                    f"# Copies the {len(kept_names)} selected photos from <SOURCE_ALL_DIR> into a fresh <TARGET_DIR>.",
                    "# Usage: bash copy_selected.sh /path/to/fotos-all /path/to/fotos-selected",
                    "set -euo pipefail",
                    "",
                    'if [ "$#" -ne 2 ]; then',
                    '  echo "Usage: bash $0 <SOURCE_ALL_DIR> <TARGET_DIR>" >&2',
                    "  exit 1",
                    "fi",
                    'SRC="${1%/}"',
                    'DST="${2%/}"',
                    'mkdir -p "$DST"',
                    "",
                ]
                for name in kept_names:
                    lines.append(f'cp -p "$SRC/{name}" "$DST/"')
                lines.append(f'echo "Copied {len(kept_names)} photos into $DST."')
                self._send(200, "text/plain; charset=utf-8", ("\n".join(lines) + "\n").encode("utf-8"))
                return
            if path.startswith("/mid/") and path.endswith(".jpg"):
                f = mid_dir / Path(path).name
                if f.is_file():
                    self._send(200, "image/jpeg", f.read_bytes())
                    return
            self._send(404, "text/plain; charset=utf-8", b"Not found")

        def do_POST(self) -> None:
            if self.path != "/api/toggle":
                self._send(404, "text/plain; charset=utf-8", b"Not found")
                return
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
            target_name = str(body["name"])
            keep = bool(body["keep"])
            merged = _load_merged(work_dir)
            for item in merged:
                if item["name"] == target_name:
                    item["keep"] = keep
            decisions = [
                {
                    "idx": m["idx"],
                    "name": m["name"],
                    "hash": m["hash"],
                    "keep": m["keep"],
                    "category": m["category"],
                    "note": m["note"],
                }
                for m in merged
            ]
            (work_dir / "selection.json").write_text(
                json.dumps({"decisions": decisions}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            self._send(200, "application/json", b'{"ok":true}')

    srv = ThreadingHTTPServer((args.host, int(args.port)), Handler)
    print(f"Review UI running at http://{args.host}:{args.port}/", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Concert photo culling tool (pack, prep, review).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser("pack", help="Downscale raw folder to 750px JPEG archive (.tar.gz).")
    p_pack.add_argument("source_dir", help="Directory with all raw photos (e.g. fotos-all/).")
    p_pack.add_argument("-o", "--output", required=True, help="Output .tar.gz file.")
    p_pack.set_defaults(func=cmd_pack)

    p_prep = sub.add_parser("prep", help="Unpack archive and build 3x4 contact sheets + meta.json.")
    p_prep.add_argument("archive", help="Path to .tar.gz created by 'pack'.")
    p_prep.add_argument("-d", "--work-dir", required=True, help="Working directory.")
    p_prep.set_defaults(func=cmd_prep)

    p_rev = sub.add_parser("review", help="Launch local browser UI to inspect/toggle selection.")
    p_rev.add_argument("work_dir", help="Working directory prepared by 'prep'.")
    p_rev.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0).")
    p_rev.add_argument("--port", type=int, default=8081, help="HTTP port (default: 8081).")
    p_rev.set_defaults(func=cmd_review)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
