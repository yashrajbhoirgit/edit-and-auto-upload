"""Shared utilities for the Your NGO NGO Reel pipeline."""

import csv
import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(dotenv_path=ROOT_DIR / ".env", override=True)


def get_logger(name: str, log_file: Path | None = None) -> logging.Logger:
    """Create a console + optional file logger."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(name)s: %(message)s")

    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger


def retry(fn: Callable[[], Any], retries: int = 3, delay: float = 2.0, logger: logging.Logger | None = None) -> Any:
    """Retry a callable with linear backoff."""
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except Exception as exc:
            last_err = exc
            if logger:
                logger.warning("Attempt %d/%d failed: %s", attempt, retries, exc)
            if attempt < retries:
                time.sleep(delay * attempt)
    raise last_err  # type: ignore[misc]


def make_job_id(source_path: Path) -> str:
    """Generate a deterministic job_id from filename, size, and mtime for idempotency."""
    stat = source_path.stat()
    raw = f"{source_path.name}:{stat.st_size}:{int(stat.st_mtime)}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    stem = "".join(c if c.isalnum() else "_" for c in source_path.stem)[:24].strip("_")
    return f"{stem}_{digest}" if stem else f"job_{digest}"


def prepare_job_dir(source_path: Path, job_id: str | None = None) -> tuple[str, Path, Path]:
    """Copy source clip into /work/<job_id>/source.<ext> idempotently."""
    jid = job_id or make_job_id(source_path)
    work_dir = ROOT_DIR / "work" / jid
    work_dir.mkdir(parents=True, exist_ok=True)
    dest = work_dir / f"source{source_path.suffix.lower()}"
    if not dest.exists() or dest.stat().st_size != source_path.stat().st_size:
        shutil.copy2(source_path, dest)
    return jid, work_dir, dest


def probe_video(video_path: Path) -> dict[str, Any]:
    """Probe video duration, resolution, fps, and audio presence via ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)

    video_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    audio_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)

    duration = float(data.get("format", {}).get("duration") or video_stream.get("duration") or 0.0)
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)

    fps_raw = video_stream.get("r_frame_rate", "30/1")
    num, den = (fps_raw.split("/") + ["1"])[:2]
    fps = round(float(num) / max(float(den), 1.0), 2)

    return {
        "duration": round(duration, 2),
        "width": width,
        "height": height,
        "fps": fps,
        "has_audio": audio_stream is not None,
    }


def log_run_csv(job_id: str, source_file: str, hook_used: str, caption: str, status: str) -> None:
    """Append a run record to logs/runs.csv."""
    csv_path = ROOT_DIR / "logs" / "runs.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists()
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(["job_id", "source_file", "hook_used", "caption", "status", "timestamp"])
        writer.writerow([
            job_id,
            source_file,
            hook_used,
            caption.replace("\n", " ")[:240],
            status,
            datetime.now(timezone.utc).isoformat(),
        ])


def blur_faces_if_needed(input_video: Path, output_video: Path, consent_verified: bool, logger: logging.Logger) -> Path:
    """Blur detected faces using OpenCV Haar cascade when consent_verified is False."""
    if consent_verified:
        logger.info("consent_verified=true -> skipping face blur.")
        return input_video

    import cv2  # lightweight opencv-python-headless

    if not hasattr(cv2, "CascadeClassifier") or not hasattr(cv2, "data"):
        logger.warning("cv2.CascadeClassifier unavailable -> applying FFmpeg privacy soft-blur fallback (consent_verified=false).")
        cmd = [
            "ffmpeg", "-y", "-i", str(input_video),
            "-vf", "gblur=sigma=8",
            "-c:v", "libx264", "-preset", "veryfast", "-c:a", "copy",
            str(output_video),
        ]
        subprocess.run(cmd, capture_output=True, check=True)
        return output_video

    logger.info("consent_verified=false -> applying automatic face blur for dignity & privacy.")
    cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    face_cascade = cv2.CascadeClassifier(cascade_path)

    cap = cv2.VideoCapture(str(input_video))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video for face blur: {input_video}")

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    temp_no_audio = output_video.with_name(output_video.stem + "_noaudio.mp4")

    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    out = cv2.VideoWriter(str(temp_no_audio), fourcc, fps, (w, h))

    frame_idx = 0
    last_faces: list[tuple[int, int, int, int]] = []
    while True:
        ret, frame = cap.read()
        if not ret:
            break
        # Detect every 3rd frame to keep CPU usage light on i5 10th gen
        if frame_idx % 3 == 0:
            small = cv2.resize(frame, (0, 0), fx=0.5, fy=0.5)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            detected = face_cascade.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=4, minSize=(20, 20))
            last_faces = [(int(x * 2), int(y * 2), int(fw * 2), int(fh * 2)) for (x, y, fw, fh) in detected]

        for (x, y, fw, fh) in last_faces:
            pad = int(0.15 * fw)
            x1, y1 = max(0, x - pad), max(0, y - pad)
            x2, y2 = min(w, x + fw + pad), min(h, y + fh + pad)
            roi = frame[y1:y2, x1:x2]
            if roi.size > 0:
                frame[y1:y2, x1:x2] = cv2.GaussianBlur(roi, (51, 51), 30)

        out.write(frame)
        frame_idx += 1

    cap.release()
    out.release()

    # Re-mux original audio if present
    probe = probe_video(input_video)
    cmd = ["ffmpeg", "-y", "-i", str(temp_no_audio)]
    if probe["has_audio"]:
        cmd += ["-i", str(input_video), "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast"]
    cmd.append(str(output_video))
    subprocess.run(cmd, capture_output=True, check=True)
    if temp_no_audio.exists():
        temp_no_audio.unlink()
    return output_video


def find_sharp_intervals(video_path: Path, min_sharpness: float = 22.0, min_contrast: float = 35.0) -> list[tuple[float, float]]:
    """Scan video at 2fps and return continuous (start, end) intervals that are sharp and not covered."""
    import tempfile
    from PIL import Image, ImageFilter, ImageStat

    meta = probe_video(video_path)
    dur = float(meta["duration"])
    sharp_flags: list[tuple[float, bool]] = []

    with tempfile.TemporaryDirectory() as td:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_path), "-vf", "fps=2,scale=320:-2", f"{td}/f_%04d.jpg", "-loglevel", "error"],
            check=True,
        )
        for idx, fp in enumerate(sorted(Path(td).glob("f_*.jpg"))):
            t = idx * 0.5
            with Image.open(fp).convert("L") as g:
                sharpness = ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).stddev[0]
                contrast = ImageStat.Stat(g).stddev[0]
                sharp_flags.append((t, sharpness >= min_sharpness and contrast >= min_contrast))

    intervals: list[tuple[float, float]] = []
    cur_start: float | None = None
    for t, is_sharp in sharp_flags:
        if is_sharp and cur_start is None:
            cur_start = t
        elif not is_sharp and cur_start is not None:
            intervals.append((cur_start, t))
            cur_start = None
    if cur_start is not None:
        intervals.append((cur_start, dur))
    return intervals

