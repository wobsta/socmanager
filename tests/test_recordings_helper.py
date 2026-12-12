from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import subprocess
import wave

from sqlalchemy import select
from sqlalchemy.orm import Session

from socmanager.helpers.recordings import (
    compute_stream_size_and_sha256,
    format_duration,
    format_exact_bytes,
    format_filesize,
    is_safe_path_component,
    iter_track_bytes,
    iter_zip_bytes,
    make_checksum_mismatch_handler,
    read_flac_duration_seconds,
    round_half_up_seconds,
    scan_tag_recording,
    stream_with_sha256_check,
    update_webdav_password,
)
from socmanager.models import RecordingFile, Tag


def create_sample_recording_tree(
    root: Path,
    slug: str,
    track_samples: list[tuple[str, int, int]],
    *,
    sample_rate: int = 44100,
) -> None:
    """Create deterministic .flac and stub .mp3 files with fixed mtimes for tests."""
    flac_dir = root / "flac" / slug
    mp3_dir = root / "mp3" / slug
    flac_dir.mkdir(parents=True, exist_ok=True)
    mp3_dir.mkdir(parents=True, exist_ok=True)

    max_mtime = max(mt for _, _, mt in track_samples)
    for stem, n_samples, mtime in track_samples:
        tmp_wav = flac_dir / f"{stem}_tmp.wav"
        with wave.open(str(tmp_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(b"\x00\x00\x00\x00" * n_samples)
        out_flac = flac_dir / f"{stem}.flac"
        subprocess.run(
            ["flac", "-s", "-o", str(out_flac), str(tmp_wav)],
            check=True,
        )
        tmp_wav.unlink()

        # Synthetic valid MPEG1 Layer III 128kbps 44.1kHz frames (417 bytes/frame)
        mp3_frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + (b"\x00" * 413)
        out_mp3 = mp3_dir / f"{stem}.mp3"
        out_mp3.write_bytes(mp3_frame * 20)

        import os

        os.utime(out_flac, (mtime, mtime))
        os.utime(out_mp3, (mtime, mtime))

    import os

    os.utime(flac_dir, (max_mtime, max_mtime))
    os.utime(mp3_dir, (max_mtime, max_mtime))


def test_rounding_and_formatting_helpers():
    # Standard 0.5 threshold half-up rounding (not Python banker's rounding!)
    assert round_half_up_seconds(Decimal("2.499")) == 2
    assert round_half_up_seconds(Decimal("2.500")) == 3
    assert round_half_up_seconds(Decimal("0.500")) == 1

    assert format_duration(0) == "0:00"
    assert format_duration(65) == "1:05"
    assert format_duration(3723) == "1:02:03"

    assert format_filesize(512) == "512\u00a0B"
    assert format_filesize(2048) == "2,0\u00a0kB"
    assert format_filesize(5 * 1024 * 1024) == "5,0\u00a0MB"
    assert format_filesize(3 * 1024 * 1024 * 1024) == "3,00\u00a0GB"
    assert format_exact_bytes(1342177) == "1.342.177\u00a0Bytes"

    assert is_safe_path_component("20261120_schumann_nachtlied_peri") is True
    assert is_safe_path_component("../secret") is False
    assert is_safe_path_component("a/b") is False
    assert is_safe_path_component(".hidden") is False


def test_scan_reproducibility_integer_duration_sum_and_checksum_verification(
    tmp_path: Path, app, db_session: Session, soc_world: dict
):
    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    slug = peri_tag.recording
    assert slug == "20261120_schumann_nachtlied_peri"

    # Two tracks of 1.50s each (66150 / 44100 = 1.5s):
    # Each track rounds half-up to 2s, and ZIP total MUST be 2 + 2 = 4s (not round(3.0) = 3s)!
    create_sample_recording_tree(
        tmp_path,
        slug,
        [
            ("01_nachtlied", 66150, 1763668800),
            ("02_peri_teil1", 66150, 1763672400),
        ],
    )

    assert (
        read_flac_duration_seconds(tmp_path / "flac" / slug / "01_nachtlied.flac")
        == 2
    )

    progress_lines = list(scan_tag_recording(db_session, peri_tag, tmp_path))
    db_session.commit()
    assert any("Fertig (9 Einträge)" in line for line in progress_lines)

    rows = {
        rf.filename: rf
        for rf in db_session.scalars(
            select(RecordingFile).where(RecordingFile.tag_id == peri_tag.id)
        ).all()
    }
    assert len(rows) == 9
    assert all(rf.checksum_ok is True for rf in rows.values())

    # Individual tracks = 2s each; all 3 ZIPs = exact integer sum 2 + 2 = 4s
    for track_name in (
        "01_nachtlied.flac",
        "01_nachtlied.wav",
        "01_nachtlied.mp3",
        "02_peri_teil1.flac",
        "02_peri_teil1.wav",
        "02_peri_teil1.mp3",
    ):
        assert rows[track_name].duration == 2

    for zip_fmt in ("mp3", "flac", "wav"):
        zip_row = rows[f"{slug}_{zip_fmt}.zip"]
        assert zip_row.duration == 4
        # Re-streaming the on-the-fly ZIP matches stored size and sha256 byte-for-byte
        live_size, live_sha = compute_stream_size_and_sha256(
            iter_zip_bytes(tmp_path, slug, zip_fmt)
        )
        assert live_size == zip_row.size
        assert live_sha == zip_row.sha256

    # Re-streaming on-the-fly WAV matches stored size and sha256 byte-for-byte
    wav_row = rows["01_nachtlied.wav"]
    w_size, w_sha = compute_stream_size_and_sha256(
        iter_track_bytes(tmp_path, slug, "01_nachtlied.wav")
    )
    assert w_size == wav_row.size
    assert w_sha == wav_row.sha256

    # 1. Aborted/cancelled stream mid-flight must NOT mark checksum_ok = False
    mismatch_cb = make_checksum_mismatch_handler(app)
    mp3_row = rows["01_nachtlied.mp3"]
    partial_gen = stream_with_sha256_check(
        iter([b"first-chunk", b"second-chunk"]),
        recording_file_id=mp3_row.id,
        expected_sha256=mp3_row.sha256,
        expected_size=mp3_row.size,
        on_mismatch=mismatch_cb,
    )
    assert next(partial_gen) == b"first-chunk"
    partial_gen.close()
    db_session.refresh(mp3_row)
    assert mp3_row.checksum_ok is True

    # 2. Tampered file on disk completing full stream flips checksum_ok = False!
    mp3_disk = tmp_path / "mp3" / slug / "01_nachtlied.mp3"
    mp3_disk.write_bytes(mp3_disk.read_bytes() + b"corrupted")
    list(
        stream_with_sha256_check(
            iter_track_bytes(tmp_path, slug, "01_nachtlied.mp3"),
            recording_file_id=mp3_row.id,
            expected_sha256=mp3_row.sha256,
            expected_size=mp3_row.size,
            on_mismatch=mismatch_cb,
        )
    )
    db_session.refresh(mp3_row)
    assert mp3_row.checksum_ok is False

    # 3. Re-scanning after removing track 2 updates checksum_ok=True and deletes stale track 2 rows
    (tmp_path / "flac" / slug / "02_peri_teil1.flac").unlink()
    (tmp_path / "mp3" / slug / "02_peri_teil1.mp3").unlink()
    list(scan_tag_recording(db_session, peri_tag, tmp_path))
    db_session.commit()
    rows_after = {
        rf.filename: rf
        for rf in db_session.scalars(
            select(RecordingFile).where(RecordingFile.tag_id == peri_tag.id)
        ).all()
    }
    assert len(rows_after) == 6  # 3 tracks + 3 zips
    assert rows_after["01_nachtlied.mp3"].checksum_ok is True


def test_update_webdav_htpasswd_roundtrip(tmp_path: Path):
    pw_file = tmp_path / "spool" / "webdav-passwd"
    update_webdav_password("/usr/bin/htpasswd", pw_file, 42, "Ab3x")
    assert pw_file.is_file()

    # Verify with htpasswd -vb (exit 0 = valid, non-zero = invalid)
    ok = subprocess.run(
        ["/usr/bin/htpasswd", "-vb", str(pw_file), "m42", "Ab3x"],
        capture_output=True,
    )
    assert ok.returncode == 0

    bad = subprocess.run(
        ["/usr/bin/htpasswd", "-vb", str(pw_file), "m42", "Wrong"],
        capture_output=True,
    )
    assert bad.returncode != 0

    # Updating existing file (without -c) preserves earlier users and updates m42
    update_webdav_password("/usr/bin/htpasswd", pw_file, 99, "Zz9k")
    update_webdav_password("/usr/bin/htpasswd", pw_file, 42, "Ne8w")
    assert (
        subprocess.run(
            ["/usr/bin/htpasswd", "-vb", str(pw_file), "m99", "Zz9k"],
            capture_output=True,
        ).returncode
        == 0
    )
    assert (
        subprocess.run(
            ["/usr/bin/htpasswd", "-vb", str(pw_file), "m42", "Ne8w"],
            capture_output=True,
        ).returncode
        == 0
    )
