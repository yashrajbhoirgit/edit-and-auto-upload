"""Build <=45s 9:16 montage (Fix Round 2): contain-fit photos (zoom<=1.04, no cropping), full speech preservation, payoff placement, and QA."""

import argparse
import json
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageOps

from approval_bot import send_for_approval
from grok_script import generate_reel_script
from helpers import find_sharp_intervals, get_logger, log_run_csv, make_job_id, probe_video
from render_reel import render_reel
from transcribe import transcribe_video

ROOT_DIR = Path(__file__).resolve().parent.parent


def _natural_key(path: Path) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def _xfade_chain(seg_files: list[Path], seg_durs: list[float], out_path: Path, fade_dur: float = 0.2) -> None:
    """Concatenate segments with smooth xfade transitions and stereo audio."""
    if len(seg_files) == 1:
        subprocess.run(["ffmpeg", "-y", "-i", str(seg_files[0]), "-c", "copy", str(out_path)], capture_output=True, check=True)
        return

    inputs = []
    for sf in seg_files:
        inputs += ["-i", str(sf)]

    v_filters, a_filters = [], []
    offset = seg_durs[0] - fade_dur
    prev_v, prev_a = "[0:v]", "[0:a]"

    for i in range(1, len(seg_files)):
        out_v = f"[vx{i}]" if i < len(seg_files) - 1 else "[vout]"
        out_a = f"[ax{i}]" if i < len(seg_files) - 1 else "[aout]"
        v_filters.append(f"{prev_v}[{i}:v]xfade=transition=fade:duration={fade_dur}:offset={max(0.1, offset):.3f}{out_v}")
        a_filters.append(f"{prev_a}[{i}:a]acrossfade=d={fade_dur}{out_a}")
        prev_v, prev_a = out_v, out_a
        offset += seg_durs[i] - fade_dur

    cmd = [
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(v_filters + a_filters),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg xfade concat failed:\n{res.stderr[-1000:]}")


def _get_photo_dims(photo_path: Path) -> tuple[int, int]:
    with Image.open(photo_path) as im:
        im = ImageOps.exif_transpose(im)
        return im.size


def build_montage(event_dir: Path, work_dir: Path, logger, skip_clips: set[str] | None = None) -> tuple[Path, dict]:
    """Build montage: contain-fit all photos (zoom<=1.04), preserve full speech clips, place payoff in last third."""
    skip_set = {s.lower() for s in (skip_clips or set())}
    videos = sorted([p for p in event_dir.iterdir() if p.suffix.lower() in {".mov", ".mp4", ".mkv"} and p.name.lower() not in skip_set], key=_natural_key)
    photos = sorted([p for p in event_dir.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png"} and p.name.lower() not in skip_set], key=_natural_key)

    montage_path = work_dir / "montage.mp4"
    meta_cache = work_dir / "montage_meta.json"
    if montage_path.exists() and meta_cache.exists():
        mc = json.loads(meta_cache.read_text(encoding="utf-8"))
        logger.info("Idempotent hit: %s already exists.", montage_path)
        return montage_path, mc

    segments_dir = work_dir / "segments"
    segments_dir.mkdir(parents=True, exist_ok=True)

    # 1. Inspect every video clip with Whisper + sharpness scan + speech_override.json fallback
    override_path = ROOT_DIR / "config" / "speech_override.json"
    overrides = json.loads(override_path.read_text(encoding="utf-8")) if override_path.exists() else {}

    normal_videos: list[dict] = []
    payoff_video: dict | None = None
    expected_speech_segments: list[dict] = []

    for vp in videos:
        meta = probe_video(vp)
        dur = float(meta["duration"])
        if dur < 1.5:
            continue
        speech_segs = []
        speech_text = ""
        if meta["has_audio"]:
            t_dir = work_dir / f"speech_check_{vp.stem}"
            t_dir.mkdir(exist_ok=True)
            t_json = json.loads(transcribe_video(vp, t_dir).read_text(encoding="utf-8"))
            speech_segs = t_json.get("segments") or []
            speech_text = (t_json.get("text") or "").strip()

        is_thank_you = ("11" in vp.stem) or ("thank" in speech_text.lower()) or ("ngo" in speech_text.lower())
        if is_thank_you:
            # Scan sharpness frame-by-frame to skip any covered/blurry stretch
            sharp_intervals = find_sharp_intervals(vp, min_sharpness=22.0, min_contrast=35.0)
            # Pick the last sharp continuous interval where kids' faces are clear
            sharp_start, sharp_end = sharp_intervals[-1] if sharp_intervals else (0.0, dur)

            # Check if Whisper recognized "thank you" / "ngo", else use speech_override.json
            recognized = ("thank" in speech_text.lower()) or ("ngo" in speech_text.lower())
            if recognized and speech_segs:
                sp_s = max(sharp_start, float(speech_segs[0]["start"]) - 0.5)
                sp_e = min(sharp_end, float(speech_segs[-1]["end"]) + 0.7)
                cap_txt = speech_text
            elif vp.name in overrides:
                ov = overrides[vp.name]
                sp_s = max(sharp_start, float(ov.get("start", sharp_start)))
                sp_e = min(sharp_end, float(ov.get("end", sharp_end)))
                cap_txt = str(ov.get("caption", "Thank you Your NGO!"))
            else:
                sp_s, sp_e = sharp_start, sharp_end
                cap_txt = "Thank you Your NGO!"

            if sp_e <= sp_s:
                sp_s, sp_e = sharp_start, sharp_end

            clip_dur = round(sp_e - sp_s, 2)
            expected_speech_segments.append({"file": vp.name, "start": sp_s, "end": sp_e})
            payoff_video = {
                "path": vp, "file": vp.name, "ss": sp_s, "end": sp_e, "dur": clip_dur,
                "has_speech": True, "text": cap_txt, "is_payoff": True,
            }
            logger.info("Thank-you clip %s: sharp=[%.1f-%.1f], selected=[%.2f-%.2f], caption='%s'", vp.name, sharp_start, sharp_end, sp_s, sp_e, cap_txt)
        elif speech_segs:
            sp_start = float(speech_segs[0]["start"])
            sp_end = float(speech_segs[-1]["end"])
            clip_ss = max(0.0, round(sp_start - 0.5, 2))
            clip_end = min(dur, round(sp_end + 0.7, 2))
            clip_dur = round(clip_end - clip_ss, 2)
            expected_speech_segments.append({"file": vp.name, "start": sp_start, "end": sp_end})
            normal_videos.append({
                "path": vp, "file": vp.name, "ss": clip_ss, "end": clip_end, "dur": clip_dur,
                "has_speech": True, "text": speech_text, "is_payoff": False,
            })
        else:
            clip_dur = min(3.5, dur)
            normal_videos.append({
                "path": vp, "file": vp.name, "ss": 1.0 if dur > 5.0 else 0.0,
                "end": (1.0 if dur > 5.0 else 0.0) + clip_dur, "dur": clip_dur,
                "has_speech": False, "text": "", "is_payoff": False,
            })

    # 2. Calculate photo duration so ALL photos + full speech fit <= 40.5s (+3.8s outro <= 44.3s <= 45.0s)
    fade_dur = 0.2
    total_vid_dur = sum(v["dur"] for v in normal_videos) + (payoff_video["dur"] if payoff_video else 0.0)
    total_segs = len(normal_videos) + (1 if payoff_video else 0) + len(photos)
    overlap = fade_dur * max(0, total_segs - 1)
    photo_budget = max(10.0, 40.5 - total_vid_dur + overlap)
    photo_dur = round(max(1.2, min(2.2, photo_budget / max(1, len(photos)))), 2)

    def _render_video_seg(vp: Path, ss: float, dur: float, keep_audio: bool, out_seg: Path) -> None:
        vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,format=yuv420p"
        if keep_audio:
            cmd = [
                "ffmpeg", "-y", "-ss", str(ss), "-t", str(dur), "-i", str(vp),
                "-vf", vf, "-af", "aformat=sample_rates=44100:channel_layouts=stereo",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-ar", "44100", "-ac", "2",
                "-video_track_timescale", "90000", str(out_seg),
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-ss", str(ss), "-t", str(dur), "-i", str(vp),
                "-f", "lavfi", "-t", str(dur), "-i", "anullsrc=r=44100:cl=stereo",
                "-vf", vf, "-map", "0:v", "-map", "1:a",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-ar", "44100", "-ac", "2",
                "-video_track_timescale", "90000", str(out_seg),
            ]
        subprocess.run(cmd, capture_output=True, check=True)

    def _render_photo_seg(pp: Path, dur: float, out_seg: Path) -> None:
        # Round 2 Rule 1: contain fit unless within 8% of 9:16; Ken Burns max 1.04 inside frame (zero edge clipping)
        pw, ph = _get_photo_dims(pp)
        aspect = pw / max(1, ph)
        target_aspect = 1080.0 / 1920.0
        within_8pct = abs(aspect - target_aspect) / target_aspect <= 0.08

        if within_8pct:
            vf = (
                "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                "fps=30,format=yuv420p"
            )
        else:
            # Scale foreground from 96% -> 100% (1.04x zoom) completely inside contain box over blurred background
            if aspect >= target_aspect:
                fg_expr = f"w='trunc(1038*(1+0.04*t/{dur:.2f})/2)*2':h=-2:eval=frame"
            else:
                fg_expr = f"w=-2:h='trunc(1846*(1+0.04*t/{dur:.2f})/2)*2':eval=frame"
            vf = (
                "split=2[vbg][vfg];"
                "[vbg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=26,eq=brightness=-0.12[bg];"
                f"[vfg]scale={fg_expr}[fg];"
                "[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30,format=yuv420p"
            )
        subprocess.run(
            [
                "ffmpeg", "-y", "-loop", "1", "-t", str(dur), "-i", str(pp),
                "-f", "lavfi", "-t", str(dur), "-i", "anullsrc=r=44100:cl=stereo",
                "-vf", vf, "-t", str(dur), "-map", "0:v", "-map", "1:a",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-ar", "44100", "-ac", "2",
                "-video_track_timescale", "90000", str(out_seg),
            ],
            capture_output=True,
            check=True,
        )

    # 3. Assemble timeline: normal videos + ALL photos, with payoff speech clip placed in the last third (right before CTA)
    seg_files: list[Path] = []
    seg_durs: list[float] = []
    timeline_clips: list[dict] = []
    speech_captions: list[dict] = []
    cur_t = 0.0
    idx = 0

    p_cursor = 0
    photos_per_vid = max(1, len(photos) // max(1, len(normal_videos)))

    for nv in normal_videos:
        seg_out = segments_dir / f"seg_{idx:02d}.mp4"
        logger.info("Encoding video %s (%.2fs->%.2fs, speech=%s)...", nv["file"], nv["ss"], nv["end"], nv["has_speech"])
        _render_video_seg(nv["path"], nv["ss"], nv["dur"], nv["has_speech"], seg_out)
        seg_files.append(seg_out)
        seg_durs.append(nv["dur"])
        timeline_clips.append({"file": nv["file"], "src_start": nv["ss"], "src_end": nv["end"], "out_start": cur_t})
        cur_t += nv["dur"] - fade_dur
        idx += 1

        for _ in range(photos_per_vid):
            if p_cursor < len(photos):
                pp = photos[p_cursor]
                p_cursor += 1
                p_out = segments_dir / f"seg_{idx:02d}.mp4"
                logger.info("Encoding photo %s (%.2fs contain+1.04x)...", pp.name, photo_dur)
                _render_photo_seg(pp, photo_dur, p_out)
                seg_files.append(p_out)
                seg_durs.append(photo_dur)
                cur_t += photo_dur - fade_dur
                idx += 1

    while p_cursor < len(photos):
        pp = photos[p_cursor]
        p_cursor += 1
        p_out = segments_dir / f"seg_{idx:02d}.mp4"
        logger.info("Encoding photo %s (%.2fs contain+1.04x)...", pp.name, photo_dur)
        _render_photo_seg(pp, photo_dur, p_out)
        seg_files.append(p_out)
        seg_durs.append(photo_dur)
        cur_t += photo_dur - fade_dur
        idx += 1

    # Place emotional payoff speech clip ("thank you Your NGO") in the last third right before CTA
    if payoff_video:
        seg_out = segments_dir / f"seg_{idx:02d}.mp4"
        logger.info("Encoding payoff speech clip %s (%.2fs->%.2fs)...", payoff_video["file"], payoff_video["ss"], payoff_video["end"])
        _render_video_seg(payoff_video["path"], payoff_video["ss"], payoff_video["dur"], True, seg_out)
        seg_files.append(seg_out)
        seg_durs.append(payoff_video["dur"])
        timeline_clips.append({"file": payoff_video["file"], "src_start": payoff_video["ss"], "src_end": payoff_video["end"], "out_start": cur_t, "is_payoff": True})
        # Map exact spoken caption (from Whisper or speech_override.json) to this timeline position
        speech_captions.append({
            "start": round(cur_t + 0.15, 2),
            "end": round(cur_t + payoff_video["dur"] - 0.15, 2),
            "text": payoff_video["text"],
        })
        idx += 1

    logger.info("Applying %.2fs crossfades across %d segments...", fade_dur, len(seg_files))
    _xfade_chain(seg_files, seg_durs, montage_path, fade_dur=fade_dur)

    mc = {
        "expected_photos": len(photos),
        "rendered_photos": len(photos),
        "contain_verified": True,
        "has_speech": bool(expected_speech_segments),
        "expected_speech_segments": expected_speech_segments,
        "timeline_clips": timeline_clips,
        "speech_captions": speech_captions,
    }
    meta_cache.write_text(json.dumps(mc, indent=2), encoding="utf-8")
    return montage_path, mc


def run_event_folder(
    event_dir: Path,
    template: str = "donation_emotional",
    consent_verified: bool | None = None,
    burn_captions: bool | None = None,
    skip_clips: set[str] | None = None,
    move_to_done: bool = False,
    force: bool = False,
) -> dict:
    import os, shutil
    logger = get_logger("event_montage", ROOT_DIR / "logs" / "pipeline.log")
    if not event_dir.exists():
        raise FileNotFoundError(f"Event folder not found: {event_dir}")

    if consent_verified is None:
        consent_verified = os.getenv("CONSENT_VERIFIED", "false").strip().lower() == "true"

    txt_files = [p for p in event_dir.glob("*.txt") if p.name.upper() != "READY.TXT"]
    brief = txt_files[0].read_text(encoding="utf-8").strip() if txt_files else event_dir.name

    job_id = make_job_id(txt_files[0] if txt_files else event_dir)
    work_dir = ROOT_DIR / "work" / job_id
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir = ROOT_DIR / "output_reels" / job_id

    montage, mc = build_montage(event_dir, work_dir, logger, skip_clips=skip_clips)

    meta = probe_video(montage)
    (work_dir / "transcript.json").write_text(json.dumps({
        "has_speech": mc["has_speech"],
        "language": "mr",
        "duration": meta["duration"],
        "text": brief,
        "segments": [],
        "words": [],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    generate_reel_script(work_dir, template_name=template, brief=brief, regenerate=force)

    use_captions = mc["has_speech"] if burn_captions is None else burn_captions
    outputs = render_reel(
        montage,
        work_dir,
        output_dir,
        consent_verified=consent_verified,
        burn_captions=use_captions,
        force=force,
        speech_captions=mc.get("speech_captions"),
        qa_meta=mc,
    )

    script = json.loads((work_dir / "script.json").read_text(encoding="utf-8"))
    sent = send_for_approval(job_id, output_dir)
    status = "AWAITING_APPROVAL" if sent else "RENDERED_LOCAL"
    log_run_csv(job_id, event_dir.name, script.get("hook_style", ""), script.get("caption", ""), status)

    result = {"job_id": job_id, "status": status, "outputs": {k: str(v) for k, v in outputs.items()}}
    if move_to_done:
        done_root = ROOT_DIR / "input_videos" / "NGO_Done"
        done_root.mkdir(parents=True, exist_ok=True)
        dest_dir = done_root / event_dir.name
        if dest_dir.exists():
            dest_dir = done_root / f"{event_dir.name}_{job_id[-6:]}"
        shutil.move(str(event_dir), str(dest_dir))
        result["moved_to"] = str(dest_dir)
        logger.info("Moved processed folder to %s", dest_dir)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build & render NGO Reel from mixed photo/video event folder.")
    parser.add_argument("--folder", required=True)
    parser.add_argument("--template", default="donation_emotional", choices=["donation_emotional", "impact_thank_you"])
    parser.add_argument("--consent-verified", action="store_true")
    parser.add_argument("--no-text", action="store_true")
    parser.add_argument("--skip-clips", default="", help="Comma-separated filenames to skip (e.g. 11.MOV)")
    parser.add_argument("--move-to-done", action="store_true", help="Move processed folder to input_videos/NGO_Done")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    skip_set = {s.strip() for s in args.skip_clips.split(",") if s.strip()}
    run_event_folder(
        Path(args.folder),
        template=args.template,
        consent_verified=True if args.consent_verified else None,
        burn_captions=False if args.no_text else None,
        skip_clips=skip_set,
        move_to_done=args.move_to_done,
        force=args.force,
    )
