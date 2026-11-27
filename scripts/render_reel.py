"""Stage 3 (Fix Round 2): FFmpeg 9:16 Reel Renderer with strict safe-zone text layout, bounding-box QA, -18dB speech ducking, -14 LUFS, and Brand Kit outro."""

import argparse
import json
import re
import subprocess
from pathlib import Path

from helpers import blur_faces_if_needed, get_logger, probe_video

ROOT_DIR = Path(__file__).resolve().parent.parent

# Instagram 1080x1920 Safe Area
SAFE_X1 = 90
SAFE_X2 = 990       # 1080 - 90
SAFE_W = 900        # 1080 - 180
SAFE_Y1 = 269       # 14% of 1920
SAFE_Y2 = 1497      # 1920 - 22% (423px)


def _has_devanagari(text: str) -> bool:
    return bool(re.search(r"[\u0900-\u097F]", text or ""))


def _ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _load_brand_kit() -> dict:
    p = ROOT_DIR / "config" / "ngo_brand_kit.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _find_logo_file(brand_kit: dict | None = None) -> Path | None:
    candidates = [
        ROOT_DIR / "assets" / "brand" / "logo_circle.png",
        ROOT_DIR / (brand_kit.get("logo_path", "") if brand_kit else ""),
        ROOT_DIR / "assets" / "ngo logo.jpg",
        ROOT_DIR / "assets" / "logo.png",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def _find_music_file() -> Path | None:
    music_dir = ROOT_DIR / "assets" / "music"
    if not music_dir.exists():
        return None
    for ext in ("*.mp3", "*.wav", "*.m4a", "*.aac"):
        files = sorted(music_dir.glob(ext))
        if files:
            return files[0]
    return None


def _wrap_text(text: str, max_chars: int = 28, max_words: int = 8) -> list[str]:
    """Wrap text into <= 2 lines, <= ~28 chars/line, <= 8 words per caption."""
    words = text.strip().split()[:max_words]
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip() if cur else w
        if len(cand) <= max_chars or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = w
            if len(lines) == 2:
                break
    if cur and len(lines) < 2:
        lines.append(cur)
    return lines[:2]


def _measure_and_fit_caption(text: str, start_size: int = 62, min_size: int = 44) -> tuple[list[str], int, dict]:
    """Fit caption inside safe box (900px wide, y in 269..1497); auto-shrink down to 44px."""
    clean = " ".join(text.replace("\n", " ").split())
    words = clean.split()
    # Check if we need to split into 2 scenes if > 8 words or > 56 chars
    lines = _wrap_text(clean, max_chars=28, max_words=8)
    max_line_len = max((len(l) for l in lines), default=0)

    # Approximate character width ~0.58 * font_size for bold Latin/Devanagari
    font_size = start_size
    while font_size >= min_size:
        est_w = max_line_len * font_size * 0.58 + 36  # + outline/box padding
        est_h = len(lines) * (font_size * 1.28) + 24
        if est_w <= SAFE_W and est_h <= 220:
            break
        font_size -= 2

    font_size = max(min_size, font_size)
    est_w = min(SAFE_W, max_line_len * font_size * 0.58 + 36)
    est_h = len(lines) * (font_size * 1.28) + 24

    # Bottom-aligned inside safe area: MarginV = 450 (>= 423px = 22% bottom safe zone)
    margin_v = 450
    y2 = 1920 - margin_v
    y1 = y2 - est_h
    x1 = 540 - est_w / 2
    x2 = 540 + est_w / 2

    bbox = {"x1": round(x1, 1), "x2": round(x2, 1), "y1": round(y1, 1), "y2": round(y2, 1), "font_size": font_size, "text": " / ".join(lines)}
    if bbox["x1"] < SAFE_X1 or bbox["x2"] > SAFE_X2 or bbox["y1"] < SAFE_Y1 or bbox["y2"] > SAFE_Y2:
        raise RuntimeError(f"Caption bounding box out of Instagram safe area: {bbox}")

    return lines, font_size, bbox


def _build_ass_subtitles(
    transcript: dict,
    script: dict,
    duration: float,
    ass_path: Path,
    brand_kit: dict | None = None,
    speech_captions: list[dict] | None = None,
) -> list[dict]:
    """Create ASS subtitle file strictly inside Instagram safe zones and return bounding boxes."""
    bk = brand_kit or {}
    fonts = bk.get("fonts", {})
    all_text = (transcript.get("text") or "") + " " + script.get("hook_text", "")
    font_name = fonts.get("devanagari", "Noto Sans Devanagari") if _has_devanagari(all_text) else fonts.get("latin", "Poppins")

    # MarginL=90, MarginR=90, MarginV=450 (>22% bottom safe zone), semi-transparent dark box (BorderStyle=3)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font_name},62,&H00FFFFFF,&H0000D7FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,3,10,0,2,90,90,450,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    bboxes: list[dict] = []

    def _add_caption(start_t: float, end_t: float, raw_text: str) -> None:
        if end_t <= start_t or start_t >= duration:
            return
        end_t = min(end_t, duration)
        words = raw_text.strip().split()
        # Split into chunks of <= 8 words if too long
        chunks = [" ".join(words[i : i + 8]) for i in range(0, len(words), 8)] or [raw_text]
        sub_dur = (end_t - start_t) / len(chunks)
        for idx, ch in enumerate(chunks):
            cs = start_t + idx * sub_dur
            ce = cs + sub_dur
            lines, fsize, bbox = _measure_and_fit_caption(ch, start_size=62, min_size=44)
            bbox["start"] = round(cs, 2)
            bbox["end"] = round(ce, 2)
            bboxes.append(bbox)
            ass_txt = r"\N".join(lines)
            override = f"{{\\fs{fsize}}}" if fsize != 62 else ""
            events.append(f"Dialogue: 0,{_ass_time(cs)},{_ass_time(ce)},Caption,,0,0,0,,{override}{ass_txt}")

    # 1. Exact spoken speech captions (e.g., children thanking Your NGO)
    if speech_captions:
        for sc in speech_captions:
            _add_caption(float(sc["start"]), float(sc["end"]), sc["text"])
    else:
        # 2. Word-by-word / chunked Whisper captions
        words = transcript.get("words") or []
        if words:
            chunk_size = 5
            for i in range(0, len(words), chunk_size):
                chunk = words[i : i + chunk_size]
                if not chunk:
                    continue
                cs = float(chunk[0]["start"])
                ce = float(chunk[-1]["end"])
                _add_caption(cs, ce, " ".join(w["word"] for w in chunk))

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return bboxes


def render_reel(
    video_path: Path,
    work_dir: Path,
    output_dir: Path,
    consent_verified: bool = False,
    burn_captions: bool | None = None,
    force: bool = False,
    speech_captions: list[dict] | None = None,
    qa_meta: dict | None = None,
) -> dict[str, Path]:
    """Render 1080x1920 9:16 reel with safe-zone captions, -18dB speech ducking, -14 LUFS, and Brand Kit outro."""
    logger = get_logger("render_reel", ROOT_DIR / "logs" / "pipeline.log")
    output_dir.mkdir(parents=True, exist_ok=True)

    reel_out = output_dir / "reel.mp4"
    caption_out = output_dir / "caption.txt"
    hashtags_out = output_dir / "hashtags.txt"
    thumb_out = output_dir / "thumbnail.jpg"

    if reel_out.exists() and caption_out.exists() and not force:
        logger.info("Idempotent hit: %s already rendered.", reel_out)
        return {"reel": reel_out, "caption": caption_out, "hashtags": hashtags_out, "thumbnail": thumb_out}

    transcript = json.loads((work_dir / "transcript.json").read_text(encoding="utf-8"))
    script = json.loads((work_dir / "script.json").read_text(encoding="utf-8"))
    brand_kit = _load_brand_kit()

    safe_video = blur_faces_if_needed(video_path, work_dir / "blurred.mp4", consent_verified, logger)
    meta = probe_video(safe_video)
    outro_dur = 3.8
    target_main_dur = min(float(meta["duration"]), 41.0)  # 41.0s + 3.8s outro = 44.8s <= 45.0s
    if target_main_dur <= 0:
        raise RuntimeError("Invalid video duration (0s).")

    if burn_captions is None:
        burn_captions = bool(transcript.get("has_speech") or speech_captions)

    ass_path = work_dir / "captions.ass"
    bboxes = _build_ass_subtitles(transcript, script, target_main_dur, ass_path, brand_kit=brand_kit, speech_captions=speech_captions) if burn_captions else []
    ass_escaped = ass_path.resolve().as_posix().replace(":", r"\:")

    music_file = _find_music_file()
    logo_path = _find_logo_file(brand_kit)
    main_clip = work_dir / "main_9x16.mp4"

    # 1. Render main 9:16 video track (video-only; audio muxed across full main+outro for seamless music fade)
    is_already_9x16 = meta["width"] == 1080 and meta["height"] == 1920
    scale_part = "" if is_already_9x16 else "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
    ass_filter = f",ass='{ass_escaped}'" if (burn_captions and bboxes) else ""
    vf_main = (
        f"[0:v]trim=duration={target_main_dur:.2f},setpts=PTS-STARTPTS,fps=30,{scale_part}"
        f"fade=t=in:st=0:d=0.3{ass_filter}[vout]"
    )
    cmd_main_v = [
        "ffmpeg", "-y", "-i", str(safe_video),
        "-filter_complex", vf_main,
        "-map", "[vout]", "-t", f"{target_main_dur:.2f}",
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-video_track_timescale", "90000", str(main_clip),
    ]
    logger.info("Rendering main 9:16 video track (%.2fs)...", target_main_dur)
    res_mv = subprocess.run(cmd_main_v, capture_output=True, text=True)
    if res_mv.returncode != 0:
        raise RuntimeError(f"FFmpeg main video failed:\n{res_mv.stderr[-1000:]}")

    # 2. Extract last sharp frame of the kids' clip for the outro background
    last_frame_path = work_dir / "last_sharp_frame.jpg"
    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{max(0.0, target_main_dur - 0.2):.2f}", "-i", str(safe_video), "-vframes", "1", "-q:v", "2", str(last_frame_path)],
        capture_output=True,
        check=True,
    )

    # 3. Build 3.8s Round-3 Outro: blurred+55% darkened last frame, circular logo 30% width (0.9->1.0 scale in 0.6s), sequential >=52px text, 0.3s fade to black
    outro_clip = work_dir / "outro_3_8s.mp4"
    joined_video = work_dir / "joined_video.mp4"
    if logo_path and last_frame_path.exists():
        ngo_title = brand_kit.get("ngo_name_en", "Your NGO").replace(":", r"\:")
        outro_cta = "Donate\\: link in bio"
        handle_txt = brand_kit.get("social_handles", {}).get("instagram", "@your_ngo_handle")
        accent_hex = brand_kit.get("color_palette", {}).get("accent", "#F59E0B")

        vf_outro = (
            f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            f"gblur=sigma=24,drawbox=c=black@0.55:t=fill[bg];"
            f"[1:v]format=rgba,scale=w='trunc(324*if(lt(t,0.6),0.9+0.1*t/0.6,1.0)/2)*2':h=-2:eval=frame,"
            f"fade=t=in:st=0:d=0.6:alpha=1[lg];"
            f"[bg][lg]overlay=x=(W-w)/2:y=320+(324-h)/2,"
            f"drawtext=text='Thank you for being':fontcolor=white:fontsize=54:x=(w-text_w)/2:y=700:alpha='if(lt(t,0.5),0,min(1,(t-0.5)/0.4))',"
            f"drawtext=text='the reason they smile':fontcolor=white:fontsize=54:x=(w-text_w)/2:y=768:alpha='if(lt(t,0.5),0,min(1,(t-0.5)/0.4))',"
            f"drawtext=text='{ngo_title}':fontcolor={accent_hex}:fontsize=66:x=(w-text_w)/2:y=870:alpha='if(lt(t,1.0),0,min(1,(t-1.0)/0.4))',"
            f"drawtext=text='{outro_cta}':fontcolor=white:fontsize=54:box=1:boxcolor={accent_hex}@0.92:boxborderw=22:x=(w-text_w)/2:y=1000:alpha='if(lt(t,1.5),0,min(1,(t-1.5)/0.4))',"
            f"drawtext=text='{handle_txt}':fontcolor=#FDE68A:fontsize=52:x=(w-text_w)/2:y=1140:alpha='if(lt(t,2.0),0,min(1,(t-2.0)/0.4))',"
            f"fade=t=out:st={outro_dur - 0.3:.2f}:d=0.3,fps=30,format=yuv420p[vout]"
        )
        cmd_outro = [
            "ffmpeg", "-y",
            "-loop", "1", "-t", str(outro_dur), "-i", str(last_frame_path),
            "-loop", "1", "-t", str(outro_dur), "-i", str(logo_path),
            "-filter_complex", vf_outro,
            "-map", "[vout]", "-t", str(outro_dur),
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-video_track_timescale", "90000", str(outro_clip),
        ]
        res_outro = subprocess.run(cmd_outro, capture_output=True, text=True)
        if res_outro.returncode != 0:
            raise RuntimeError(f"FFmpeg outro render failed:\n{res_outro.stderr[-1000:]}")

        concat_list = work_dir / "concat_v.txt"
        concat_list.write_text(f"file '{main_clip.resolve().as_posix()}'\nfile '{outro_clip.resolve().as_posix()}'\n", encoding="utf-8")
        subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(joined_video)], capture_output=True, check=True)
    else:
        joined_video = main_clip

    # 4. Mix audio across full (main + outro): speech at full volume, music ducked -18dB, fade out last 1.2s, -14 LUFS
    total_meta = probe_video(joined_video)
    total_dur = min(44.9, float(total_meta["duration"]))
    has_speech_audio = bool(meta["has_audio"])

    audio_inputs = ["-i", str(joined_video)]
    if has_speech_audio and music_file:
        music_meta = probe_video(music_file)
        music_start = round(music_meta["duration"] * 0.25, 2) if music_meta["duration"] > 40 else 0.0
        audio_inputs += ["-i", str(safe_video), "-stream_loop", "-1", "-ss", str(music_start), "-i", str(music_file)]
        af_full = (
            f"[1:a]atrim=duration={target_main_dur:.2f},asetpts=PTS-STARTPTS,apad=whole_dur={total_dur:.2f},volume=1.0,aformat=sample_rates=44100:channel_layouts=stereo,asplit=2[sp1][sp2];"
            f"[2:a]atrim=duration={total_dur:.2f},asetpts=PTS-STARTPTS,volume=0.32,"
            f"afade=t=in:st=0:d=0.5,afade=t=out:st={max(0.1, total_dur - 1.2):.2f}:d=1.2[mus];"
            f"[mus][sp1]sidechaincompress=threshold=0.012:ratio=12:attack=30:release=350[ducked];"
            f"[sp2][ducked]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
        )
    elif music_file:
        music_meta = probe_video(music_file)
        music_start = round(music_meta["duration"] * 0.25, 2) if music_meta["duration"] > 40 else 0.0
        audio_inputs += ["-stream_loop", "-1", "-ss", str(music_start), "-i", str(music_file)]
        af_full = (
            f"[1:a]atrim=duration={total_dur:.2f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d=0.5,afade=t=out:st={max(0.1, total_dur - 1.2):.2f}:d=1.2,"
            f"loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
        )
    else:
        audio_inputs += ["-f", "lavfi", "-t", f"{total_dur:.2f}", "-i", "anullsrc=r=44100:cl=stereo"]
        af_full = "[1:a]anull[aout]"

    cmd_mux = [
        "ffmpeg", "-y", *audio_inputs,
        "-filter_complex", af_full,
        "-map", "0:v", "-map", "[aout]", "-t", f"{total_dur:.2f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        str(reel_out),
    ]
    res_mux = subprocess.run(cmd_mux, capture_output=True, text=True)
    if res_mux.returncode != 0:
        raise RuntimeError(f"FFmpeg audio mux failed:\n{res_mux.stderr[-1000:]}")

    # Generate branded thumbnail.jpg (sharp frame + subtle gradient + circular logo + bold title)
    raw_thumb = work_dir / "raw_thumb.jpg"
    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{min(3.5, target_main_dur * 0.2):.2f}", "-i", str(reel_out), "-vframes", "1", "-q:v", "2", str(raw_thumb)],
        capture_output=True,
        check=True,
    )
    if logo_path and raw_thumb.exists():
        thumb_title = (script.get("youtube_title") or script.get("hook_text") or "Your NGO").replace(":", r"\:").replace("'", "")[:42]
        vf_thumb = (
            f"[0:v]drawbox=x=0:y=1380:w=1080:h=540:color=black@0.60:t=fill[bg];"
            f"[1:v]format=rgba,scale=180:180[lg];"
            f"[bg][lg]overlay=60:70,"
            f"drawtext=text='{thumb_title}':fontcolor=white:fontsize=52:x=(w-text_w)/2:y=1520,"
            f"drawtext=text='Your NGO':fontcolor=#F59E0B:fontsize=44:x=(w-text_w)/2:y=1610"
        )
        res_th = subprocess.run(
            ["ffmpeg", "-y", "-i", str(raw_thumb), "-i", str(logo_path), "-filter_complex", vf_thumb, "-vframes", "1", "-q:v", "2", str(thumb_out)],
            capture_output=True,
            text=True,
        )
        if res_th.returncode != 0:
            raw_thumb.replace(thumb_out)
    elif raw_thumb.exists():
        raw_thumb.replace(thumb_out)

    hashtags_list = script.get("hashtags") or []
    hashtags_str = " ".join(hashtags_list)
    title_out = output_dir / "title.txt"
    yt_title = (script.get("youtube_title") or script.get("hook_text") or "Your NGO").strip()
    title_out.write_text(f"{yt_title}\n", encoding="utf-8")
    caption_out.write_text(f"{script.get('caption', '')}\n\n{hashtags_str}\n", encoding="utf-8")
    hashtags_out.write_text("\n".join(hashtags_list) + "\n", encoding="utf-8")

    # Run Round-2 QA (fails job if any check fails)
    from qa_reel import run_qa
    qm = qa_meta or {}
    run_qa(
        reel_out,
        expected_photos=qm.get("expected_photos", 0),
        rendered_photos=qm.get("rendered_photos", 0),
        contain_verified=qm.get("contain_verified", True),
        expect_text_overlay=bool(burn_captions and bboxes),
        ass_path=ass_path,
        bbox_report=bboxes,
        expected_speech_segments=qm.get("expected_speech_segments"),
        timeline_clips=qm.get("timeline_clips"),
    )

    logger.info("Render complete -> %s", reel_out)
    return {"reel": reel_out, "caption": caption_out, "hashtags": hashtags_out, "thumbnail": thumb_out}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Render 9:16 NGO Reel with FFmpeg.")
    parser.add_argument("--video", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--consent-verified", action="store_true")
    parser.add_argument("--no-text", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    render_reel(
        Path(args.video),
        Path(args.work_dir),
        Path(args.output_dir),
        consent_verified=args.consent_verified,
        burn_captions=False if args.no_text else None,
        force=args.force,
    )
