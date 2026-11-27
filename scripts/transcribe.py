"""Stage 2A: Lightweight speech transcription with faster-whisper (base/small, int8)."""

import argparse
import json
import os
import subprocess
import wave
from pathlib import Path

import numpy as np

from helpers import get_logger, probe_video, retry

ROOT_DIR = Path(__file__).resolve().parent.parent


def transcribe_video(video_path: Path, work_dir: Path, force: bool = False) -> Path:
    """Transcribe speech with word-level timestamps; gracefully handle silent clips."""
    logger = get_logger("transcribe", ROOT_DIR / "logs" / "pipeline.log")
    out_path = work_dir / "transcript.json"

    if out_path.exists() and not force:
        logger.info("Idempotent hit: %s already exists.", out_path)
        return out_path

    meta = probe_video(video_path)
    if not meta.get("has_audio"):
        logger.info("No audio stream found in %s -> skipping Whisper.", video_path.name)
        result = {
            "has_speech": False,
            "language": "unknown",
            "duration": meta["duration"],
            "text": "",
            "segments": [],
            "words": [],
        }
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return out_path

    from faster_whisper import WhisperModel

    model_size = os.getenv("WHISPER_MODEL", "base").strip() or "base"
    compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip() or "int8"
    logger.info("Loading faster-whisper (%s, %s, cpu)...", model_size, compute_type)

    def _load_audio_16k(src: Path, wav_path: Path) -> np.ndarray:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(src), "-ac", "1", "-ar", "16000", "-f", "wav", str(wav_path)],
            capture_output=True,
            check=True,
        )
        with wave.open(str(wav_path), "rb") as wf:
            frames = wf.readframes(wf.getnframes())
        return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0

    def _run():
        wav_path = work_dir / "audio_16k.wav"
        audio_np = _load_audio_16k(video_path, wav_path)
        model = WhisperModel(model_size, device="cpu", compute_type=compute_type)
        segments_iter, info = model.transcribe(
            audio_np,
            beam_size=1,
            word_timestamps=True,
            vad_filter=True,
        )
        segments_list = []
        words_list = []
        full_text_parts = []

        for seg in segments_iter:
            seg_text = (seg.text or "").strip()
            if not seg_text:
                continue
            full_text_parts.append(seg_text)
            seg_words = []
            for w in (seg.words or []):
                w_item = {
                    "word": (w.word or "").strip(),
                    "start": round(float(w.start), 3),
                    "end": round(float(w.end), 3),
                }
                if w_item["word"]:
                    seg_words.append(w_item)
                    words_list.append(w_item)
            segments_list.append({
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": seg_text,
                "words": seg_words,
            })

        full_text = " ".join(full_text_parts).strip()
        return {
            "has_speech": bool(full_text),
            "language": getattr(info, "language", "unknown") or "unknown",
            "duration": meta["duration"],
            "text": full_text,
            "segments": segments_list,
            "words": words_list,
        }

    result = retry(_run, retries=2, delay=2.0, logger=logger)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Transcription complete (has_speech=%s, lang=%s, words=%d).",
                result["has_speech"], result["language"], len(result["words"]))
    return out_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Transcribe NGO clip with faster-whisper.")
    parser.add_argument("--video", required=True, help="Path to video file")
    parser.add_argument("--work-dir", required=True, help="Job work directory")
    parser.add_argument("--force", action="store_true", help="Re-transcribe even if transcript.json exists")
    args = parser.parse_args()

    transcribe_video(Path(args.video), Path(args.work_dir), force=args.force)
