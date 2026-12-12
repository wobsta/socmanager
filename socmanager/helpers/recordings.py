"""Reproducible recording downloads, FLAC/MP3 duration parsing, metadata scanning, and live SHA-256 verification."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

import click
from flask import Flask, current_app
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..db import get_engine
from ..models import Instance, RecordingFile, Tag

CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming chunks

AUDIO_MIMETYPES: dict[str, str] = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "wav": "audio/wav",
}


def round_half_up_seconds(exact_seconds: Decimal) -> int:
    """Round a non-negative duration in seconds to whole seconds at the 0.5 threshold."""
    return int(exact_seconds.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_duration(seconds: int) -> str:
    """Format whole seconds as m:ss or h:mm:ss."""
    sec = max(0, int(seconds))
    if sec >= 3600:
        return f"{sec // 3600}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60}:{sec % 60:02d}"


def format_filesize(num_bytes: int) -> str:
    """Format byte size with German decimal comma (B, kB, MB, GB)."""
    size = max(0, int(num_bytes))
    if size < 1024:
        return f"{size}\u00a0B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}".replace(".", ",") + "\u00a0kB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f}".replace(".", ",") + "\u00a0MB"
    return f"{size / (1024 * 1024 * 1024):.2f}".replace(".", ",") + "\u00a0GB"


def format_exact_bytes(num_bytes: int) -> str:
    """Format exact integer byte size with thousands separators (e.g. '1.342.177 Bytes')."""
    size = max(0, int(num_bytes))
    return f"{size:,}".replace(",", ".") + "\u00a0Bytes"


def is_safe_path_component(value: str) -> bool:
    return (
        bool(value)
        and "/" not in value
        and "\\" not in value
        and ".." not in value
        and not value.startswith(".")
    )


def read_flac_duration_seconds(flac_path: Path) -> int:
    """Parse FLAC STREAMINFO header in pure Python and return half-up rounded seconds."""
    with flac_path.open("rb") as f:
        if f.read(4) != b"fLaC":
            raise ValueError(f"Not a valid FLAC file: {flac_path}")
        while True:
            hdr = f.read(4)
            if len(hdr) < 4:
                raise ValueError(f"FLAC STREAMINFO block missing in {flac_path}")
            is_last = bool(hdr[0] & 0x80)
            block_type = hdr[0] & 0x7F
            block_len = int.from_bytes(hdr[1:4], "big")
            payload = f.read(block_len)
            if len(payload) < block_len:
                raise ValueError(f"Truncated FLAC metadata block in {flac_path}")
            if block_type == 0:
                if block_len < 18:
                    raise ValueError(f"Invalid STREAMINFO length in {flac_path}")
                packed = int.from_bytes(payload[10:18], "big")
                sample_rate = packed >> 44
                total_samples = packed & ((1 << 36) - 1)
                if sample_rate <= 0:
                    raise ValueError(f"Invalid FLAC sample rate in {flac_path}")
                return round_half_up_seconds(
                    Decimal(total_samples) / Decimal(sample_rate)
                )
            if is_last:
                raise ValueError(f"FLAC STREAMINFO block not found in {flac_path}")


# MPEG1 / MPEG2 / MPEG2.5 Layer III bitrate & sample-rate tables for standalone MP3 fallback
_MP3_BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MP3_BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MP3_SRATES = {
    3: (44100, 48000, 32000),  # MPEG Version 1
    2: (22050, 24000, 16000),  # MPEG Version 2
    0: (11025, 12000, 8000),   # MPEG Version 2.5
}


def read_mp3_duration_seconds(mp3_path: Path) -> int:
    """Fallback pure-Python MPEG Layer III frame scanner when no sibling FLAC exists."""
    data = mp3_path.read_bytes()
    pos = 0
    n = len(data)
    # Skip ID3v2 tag if present
    if n >= 10 and data[:3] == b"ID3":
        synchsafe = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        pos = 10 + synchsafe

    total_samples = 0
    first_srate = 0
    while pos + 4 <= n:
        if data[pos] != 0xFF or (data[pos + 1] & 0xE0) != 0xE0:
            pos += 1
            continue
        b1, b2 = data[pos + 1], data[pos + 2]
        version_id = (b1 >> 3) & 0x03
        layer_id = (b1 >> 1) & 0x03
        bitrate_idx = (b2 >> 4) & 0x0F
        srate_idx = (b2 >> 2) & 0x03
        padding = (b2 >> 1) & 0x01
        if (
            version_id not in _MP3_SRATES
            or layer_id != 1  # Layer III
            or bitrate_idx in (0, 15)
            or srate_idx == 3
        ):
            pos += 1
            continue
        srate = _MP3_SRATES[version_id][srate_idx]
        if version_id == 3:
            bitrate = _MP3_BITRATES_V1_L3[bitrate_idx] * 1000
            spf = 1152
            frame_len = (144 * bitrate) // srate + padding
        else:
            bitrate = _MP3_BITRATES_V2_L3[bitrate_idx] * 1000
            spf = 576
            frame_len = (72 * bitrate) // srate + padding
        if frame_len <= 0:
            pos += 1
            continue
        if first_srate == 0:
            first_srate = srate
        total_samples += spf
        pos += frame_len

    if first_srate <= 0:
        return 0
    return round_half_up_seconds(Decimal(total_samples) / Decimal(first_srate))


def list_format_files(recording_root: Path, slug: str, fmt: str) -> list[str]:
    """List sorted track filenames for 'mp3', 'flac', or virtual 'wav'."""
    if not is_safe_path_component(slug) or fmt not in ("mp3", "flac", "wav"):
        return []
    if fmt == "wav":
        flac_dir = recording_root / "flac" / slug
        if not flac_dir.is_dir():
            return []
        return [
            f"{name[:-5]}.wav"
            for name in sorted(os.listdir(flac_dir))
            if name.endswith(".flac") and not name.startswith(".")
        ]

    target_dir = recording_root / fmt / slug
    if not target_dir.is_dir():
        return []
    ext = f".{fmt}"
    return [
        name
        for name in sorted(os.listdir(target_dir))
        if name.endswith(ext) and not name.startswith(".")
    ]


def iter_track_bytes(
    recording_root: Path, slug: str, filename: str
) -> Iterator[bytes]:
    """Stream bytes of an individual .mp3, .flac, or on-the-fly decoded .wav file."""
    if not is_safe_path_component(slug) or not is_safe_path_component(filename):
        raise FileNotFoundError("Invalid recording path component.")
    if "." not in filename:
        raise FileNotFoundError("Missing file extension.")
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext not in ("mp3", "flac", "wav"):
        raise FileNotFoundError(f"Unsupported audio format: {ext}")

    allowed = list_format_files(recording_root, slug, ext)
    if filename not in allowed:
        raise FileNotFoundError(f"Track {filename!r} not found in {slug!r}.")

    if ext == "wav":
        flac_path = recording_root / "flac" / slug / f"{filename[:-4]}.flac"
        proc = subprocess.Popen(
            ["flac", "-sdc", str(flac_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        try:
            while True:
                buf = proc.stdout.read(CHUNK_SIZE)
                if not buf:
                    break
                yield buf
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"flac -sdc exited with status {rc}")
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait()
        return

    disk_path = recording_root / ext / slug / filename
    with disk_path.open("rb") as f:
        while True:
            buf = f.read(CHUNK_SIZE)
            if not buf:
                break
            yield buf


def iter_zip_bytes(
    recording_root: Path, slug: str, fmt: str
) -> Iterator[bytes]:
    """Build a reproducible store-only (-qX0r) ZIP in a temp directory and stream it."""
    if not is_safe_path_component(slug) or fmt not in ("mp3", "flac", "wav"):
        raise FileNotFoundError("Invalid recording ZIP request.")

    files = list_format_files(recording_root, slug, fmt)
    if not files:
        raise FileNotFoundError(f"No {fmt} tracks found for {slug!r}.")

    with tempfile.TemporaryDirectory(prefix="socmanager_zip_") as tmpdir:
        tmp_path = Path(tmpdir)
        out_zip = tmp_path / f"{slug}_{fmt}.zip"
        if fmt == "wav":
            flac_dir = recording_root / "flac" / slug
            wav_sub = tmp_path / slug
            wav_sub.mkdir()
            rel_files: list[str] = []
            for wav_name in files:
                stem = wav_name[:-4]
                src_flac = flac_dir / f"{stem}.flac"
                dst_wav = wav_sub / wav_name
                subprocess.run(
                    ["flac", "-sdo", str(dst_wav), str(src_flac)],
                    check=True,
                )
                rel_files.append(f"{slug}/{wav_name}")
            st = flac_dir.stat()
            os.utime(wav_sub, ns=(st.st_atime_ns, st.st_mtime_ns))
            subprocess.run(
                ["zip", "-qX0r", str(out_zip), *rel_files],
                cwd=str(tmp_path),
                check=True,
            )
        else:
            fmt_root = recording_root / fmt
            rel_files = [f"{slug}/{fname}" for fname in files]
            subprocess.run(
                ["zip", "-qX0r", str(out_zip), *rel_files],
                cwd=str(fmt_root),
                check=True,
            )

        with out_zip.open("rb") as f:
            while True:
                buf = f.read(CHUNK_SIZE)
                if not buf:
                    break
                yield buf


def compute_stream_size_and_sha256(chunks: Iterator[bytes]) -> tuple[int, str]:
    hasher = hashlib.sha256()
    total = 0
    for chunk in chunks:
        hasher.update(chunk)
        total += len(chunk)
    return total, hasher.hexdigest()


def stream_with_sha256_check(
    raw_chunks: Iterator[bytes],
    *,
    recording_file_id: int | None,
    expected_sha256: str | None,
    expected_size: int | None,
    on_mismatch: Callable[[int], None] | None,
) -> Iterator[bytes]:
    """Yield chunks while computing SHA-256; mark checksum_ok=False if full stream mismatches."""
    hasher = hashlib.sha256()
    total_bytes = 0
    completed = False
    try:
        for chunk in raw_chunks:
            hasher.update(chunk)
            total_bytes += len(chunk)
            yield chunk
        completed = True
    finally:
        if (
            completed
            and recording_file_id is not None
            and expected_sha256 is not None
            and on_mismatch is not None
        ):
            digest_mismatch = hasher.hexdigest() != expected_sha256
            size_mismatch = (
                expected_size is not None and total_bytes != expected_size
            )
            if digest_mismatch or size_mismatch:
                on_mismatch(recording_file_id)


def make_checksum_mismatch_handler(app: Flask | None = None) -> Callable[[int], None]:
    """Build a callback that flips RecordingFile.checksum_ok = False in PostgreSQL."""
    target_app = app or current_app._get_current_object()  # type: ignore[attr-defined]
    get_engine(target_app)
    factory = target_app.extensions["sqlalchemy_session_factory"]

    def _mark_failed(recording_file_id: int) -> None:
        with factory() as session:
            session.execute(
                update(RecordingFile)
                .where(RecordingFile.id == recording_file_id)
                .values(checksum_ok=False)
            )
            session.commit()

    return _mark_failed


def scan_tag_recording(
    session: Session, tag: Tag, recording_root: Path
) -> Iterator[str]:
    """Scan all MP3/FLAC/WAV tracks and reproducible ZIPs for a Tag and upsert RecordingFile rows."""
    slug = (tag.recording or "").strip()
    if not slug:
        return
    if not is_safe_path_component(slug):
        raise ValueError(f"Unsafe recording directory name on tag {tag.name!r}: {slug!r}")

    existing_by_name: dict[str, RecordingFile] = {
        rf.filename: rf
        for rf in session.scalars(
            select(RecordingFile).where(RecordingFile.tag_id == tag.id)
        ).all()
    }
    seen_names: set[str] = set()

    def _upsert(
        filename: str,
        ts: datetime.datetime,
        duration: int,
        size: int,
        sha256_hex: str,
    ) -> RecordingFile:
        seen_names.add(filename)
        row = existing_by_name.get(filename)
        if row is None:
            row = RecordingFile(
                tag_id=tag.id,
                filename=filename,
                timestamp=ts,
                duration=duration,
                size=size,
                sha256=sha256_hex,
                checksum_ok=True,
            )
            session.add(row)
            existing_by_name[filename] = row
        else:
            row.timestamp = ts
            row.duration = duration
            row.size = size
            row.sha256 = sha256_hex
            row.checksum_ok = True
        return row

    yield f"[{tag.name}] Scanne Aufnahme {slug} …\n"

    flac_durations: dict[str, int] = {}
    flac_files = list_format_files(recording_root, slug, "flac")
    flac_ts_list: list[datetime.datetime] = []
    flac_dur_sum = 0

    for flac_name in flac_files:
        stem = flac_name[:-5]
        flac_path = recording_root / "flac" / slug / flac_name
        st = flac_path.stat()
        ts = datetime.datetime.fromtimestamp(int(st.st_mtime))
        dur = read_flac_duration_seconds(flac_path)
        flac_durations[stem] = dur
        flac_ts_list.append(ts)
        flac_dur_sum += dur

        f_size, f_sha = compute_stream_size_and_sha256(
            iter_track_bytes(recording_root, slug, flac_name)
        )
        _upsert(flac_name, ts, dur, f_size, f_sha)
        yield (
            f"  {flac_name}: {format_duration(dur)}, "
            f"{format_filesize(f_size)}, sha256={f_sha[:12]}…\n"
        )

        wav_name = f"{stem}.wav"
        w_size, w_sha = compute_stream_size_and_sha256(
            iter_track_bytes(recording_root, slug, wav_name)
        )
        _upsert(wav_name, ts, dur, w_size, w_sha)
        yield (
            f"  {wav_name}: {format_duration(dur)}, "
            f"{format_filesize(w_size)}, sha256={w_sha[:12]}…\n"
        )

    mp3_files = list_format_files(recording_root, slug, "mp3")
    mp3_ts_list: list[datetime.datetime] = []
    mp3_dur_sum = 0
    for mp3_name in mp3_files:
        stem = mp3_name[:-4]
        mp3_path = recording_root / "mp3" / slug / mp3_name
        st = mp3_path.stat()
        ts = datetime.datetime.fromtimestamp(int(st.st_mtime))
        dur = (
            flac_durations[stem]
            if stem in flac_durations
            else read_mp3_duration_seconds(mp3_path)
        )
        mp3_ts_list.append(ts)
        mp3_dur_sum += dur

        m_size, m_sha = compute_stream_size_and_sha256(
            iter_track_bytes(recording_root, slug, mp3_name)
        )
        _upsert(mp3_name, ts, dur, m_size, m_sha)
        yield (
            f"  {mp3_name}: {format_duration(dur)}, "
            f"{format_filesize(m_size)}, sha256={m_sha[:12]}…\n"
        )

    if mp3_files:
        mp3_zip_name = f"{slug}_mp3.zip"
        z_size, z_sha = compute_stream_size_and_sha256(
            iter_zip_bytes(recording_root, slug, "mp3")
        )
        _upsert(mp3_zip_name, max(mp3_ts_list), mp3_dur_sum, z_size, z_sha)
        yield (
            f"  {mp3_zip_name}: {format_duration(mp3_dur_sum)}, "
            f"{format_filesize(z_size)}, sha256={z_sha[:12]}…\n"
        )

    if flac_files:
        for zip_fmt in ("flac", "wav"):
            zip_name = f"{slug}_{zip_fmt}.zip"
            z_size, z_sha = compute_stream_size_and_sha256(
                iter_zip_bytes(recording_root, slug, zip_fmt)
            )
            _upsert(zip_name, max(flac_ts_list), flac_dur_sum, z_size, z_sha)
            yield (
                f"  {zip_name}: {format_duration(flac_dur_sum)}, "
                f"{format_filesize(z_size)}, sha256={z_sha[:12]}…\n"
            )

    for stale_name, stale_row in list(existing_by_name.items()):
        if stale_name not in seen_names:
            session.delete(stale_row)
            yield f"  entfernt (nicht mehr vorhanden): {stale_name}\n"

    session.flush()
    yield f"[{tag.name}] Fertig ({len(seen_names)} Einträge).\n"


def update_webdav_password(
    htpasswd_bin: str, passwd_file: Path, member_id: int, raw_password: str
) -> None:
    """Update m<member_id> entry in Apache/Nginx WebDAV htpasswd file without shell."""
    passwd_file.parent.mkdir(parents=True, exist_ok=True)
    flags = ["-cb"] if not passwd_file.exists() else ["-b"]
    subprocess.run(
        [
            htpasswd_bin,
            *flags,
            str(passwd_file),
            f"m{member_id}",
            raw_password,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@click.command("scan-recordings")
@click.option("--tag", "tag_name", default=None, help="Only scan a single Tag by name.")
def scan_recordings_command(tag_name: str | None) -> None:
    """Scan on-disk FLAC/MP3 directories and populate recording_file metadata."""
    recording_root = Path(current_app.config["RECORDING_PATH"])
    engine = get_engine()
    with Session(engine) as session:
        stmt = (
            select(Tag)
            .join(Instance, Tag.instance_id == Instance.id)
            .where(
                Instance.name == current_app.config["INSTANCE_NAME"],
                Tag.recording.is_not(None),
                Tag.recording != "",
            )
            .order_by(Tag.id)
        )
        if tag_name:
            stmt = stmt.where(Tag.name == tag_name)
        tags = session.scalars(stmt).all()
        if not tags:
            click.echo("Keine Tags mit Aufnahme-Verzeichnis gefunden.")
            return
        for t in tags:
            slug = (t.recording or "").strip()
            has_flac = (recording_root / "flac" / slug).is_dir()
            has_mp3 = (recording_root / "mp3" / slug).is_dir()
            if not has_flac and not has_mp3:
                click.echo(f"[{t.name}] Übersprungen ({slug} nicht unter {recording_root}).")
                continue
            for line in scan_tag_recording(session, t, recording_root):
                click.echo(line, nl=False)
            session.commit()


def init_app(app: Flask) -> None:
    app.cli.add_command(scan_recordings_command)
