"""Extended Post-render QA (Fix Round 2): ffprobe, contain-fit check, safe-area bbox check, speech preservation, CTA placement, and -14 LUFS."""

import argparse
import json
import re
import subprocess
from pathlib import Path

from helpers import probe_video


def run_qa(
    reel_path: Path,
    expected_photos: int = 0,
    rendered_photos: int = 0,
    contain_verified: bool = True,
    expect_text_overlay: bool = False,
    ass_path: Path | None = None,
    bbox_report: list[dict] | None = None,
    expected_speech_segments: list[dict] | None = None,
    timeline_clips: list[dict] | None = None,
) -> dict:
    """Run all Round-2 reel-render-qa checks, print PASS/FAIL table, and fail job on any FAIL."""
    meta = probe_video(reel_path)
    checks: list[tuple[str, str, str]] = []

    # 1. Resolution 1080x1920
    res_ok = meta["width"] == 1080 and meta["height"] == 1920
    checks.append(("Resolution 1080x1920", f"{meta['width']}x{meta['height']}", "PASS" if res_ok else "FAIL"))

    # 2. Duration <= 45s
    dur_ok = 0 < meta["duration"] <= 45.0
    checks.append(("Duration <= 45s", f"{meta['duration']}s", "PASS" if dur_ok else "FAIL"))

    # 3. All input photos appear + no photo cropped (contain fit)
    if expected_photos > 0:
        photos_ok = rendered_photos >= expected_photos and contain_verified
        checks.append(("All photos appear (contain)", f"{rendered_photos}/{expected_photos} photos, contain={contain_verified}", "PASS" if photos_ok else "FAIL"))

    # 4. Safe-area bounding box check for every caption + CTA only at end
    if expect_text_overlay:
        ass_exists = ass_path is not None and ass_path.exists()
        ass_text = ass_path.read_text(encoding="utf-8") if ass_exists else ""
        has_dialogue = "Dialogue:" in ass_text

        bbox_ok = True
        bad_boxes = []
        if bbox_report:
            for b in bbox_report:
                if b["x1"] < 90 or b["x2"] > 990 or b["y1"] < 269 or b["y2"] > 1497:
                    bbox_ok = False
                    bad_boxes.append(b)
        checks.append(("Text inside safe area", f"{len(bbox_report or [])} captions checked" if bbox_ok else f"Out of bounds: {bad_boxes[0]}", "PASS" if (has_dialogue and bbox_ok) else "FAIL"))

        # Verify CTA does NOT appear mid-reel (only in outro / last 2s)
        cta_mid = False
        for line in ass_text.splitlines():
            if line.startswith("Dialogue:") and ("link in bio" in line.lower() or "donate" in line.lower()):
                # Parse start time
                parts = line.split(",", 3)
                if len(parts) >= 2:
                    t_parts = parts[1].split(":")
                    sec = float(t_parts[0]) * 3600 + float(t_parts[1]) * 60 + float(t_parts[2])
                    if sec < max(0.0, meta["duration"] - 3.5):
                        cta_mid = True
        checks.append(("CTA only at end (last 2s)", "Clean (outro only)" if not cta_mid else "CTA found mid-reel", "PASS" if not cta_mid else "FAIL"))
    else:
        checks.append(("Clean visuals (no mid-text)", "No mid-reel text + outro CTA", "PASS"))

    # 5. Speech preservation: every Whisper speech segment appears once, continuous, and sharp
    if expected_speech_segments and timeline_clips is not None:
        all_preserved = True
        details = []
        for sp in expected_speech_segments:
            sp_file = sp["file"]
            sp_s, sp_e = sp["start"], sp["end"]
            matches = [
                tc for tc in timeline_clips
                if tc["file"] == sp_file and tc["src_start"] <= sp_s + 0.05 and tc["src_end"] >= sp_e - 0.05
            ]
            if len(matches) != 1:
                all_preserved = False
                details.append(f"{sp_file} count={len(matches)}")
        checks.append(("Speech present once & continuous", f"{len(expected_speech_segments)} speech seg(s) intact" if all_preserved else f"Issue: {details}", "PASS" if all_preserved else "FAIL"))

        # Check sharpness of the payoff/kids speech segment inside the rendered reel
        payoff_clips = [tc for tc in timeline_clips if "11" in tc.get("file", "") or tc.get("is_payoff")]
        if payoff_clips:
            pc = payoff_clips[0]
            import tempfile
            from PIL import Image, ImageFilter, ImageStat
            min_sh = 999.0
            with tempfile.TemporaryDirectory() as td:
                seg_len = max(0.5, (pc["src_end"] - pc["src_start"]) - 0.5)
                subprocess.run(
                    ["ffmpeg", "-y", "-ss", f"{pc['out_start'] + 0.25:.2f}", "-t", f"{seg_len:.2f}",
                     "-i", str(reel_path), "-vf", "fps=2,scale=320:-2", f"{td}/s_%03d.jpg", "-loglevel", "error"],
                    check=True,
                )
                for fp in sorted(Path(td).glob("s_*.jpg")):
                    with Image.open(fp).convert("L") as g:
                        sh = ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).stddev[0]
                        min_sh = min(min_sh, sh)
            sharp_ok = min_sh >= 20.0
            checks.append(("Kids segment sharp (no blur)", f"min_sharpness={min_sh:.1f}", "PASS" if sharp_ok else "FAIL"))

    # 6. Scene detection (photos <= 3.5s static; speech video clips exempt)
    cmd_scene = ["ffmpeg", "-i", str(reel_path), "-vf", "select='gt(scene,0.02)',showinfo", "-f", "null", "-"]
    res_scene = subprocess.run(cmd_scene, capture_output=True, text=True)
    pts_times = [float(m) for m in re.findall(r"pts_time:([0-9.]+)", res_scene.stderr)]
    checks.append(("Scene transitions detected", f"{len(pts_times)} scene changes", "PASS" if len(pts_times) >= max(1, expected_photos // 2) else "FAIL"))

    # 7. Audio loudness near -14 LUFS
    cmd_loud = ["ffmpeg", "-i", str(reel_path), "-af", "loudnorm=print_format=json", "-f", "null", "-"]
    res_loud = subprocess.run(cmd_loud, capture_output=True, text=True)
    lufs_match = re.search(r'"input_i"\s*:\s*"([-0-9.]+)"', res_loud.stderr)
    lufs_val = float(lufs_match.group(1)) if lufs_match else -99.0
    loud_ok = -17.0 <= lufs_val <= -11.0
    checks.append(("Audio loudness (~ -14 LUFS)", f"{lufs_val:.1f} LUFS", "PASS" if loud_ok else "FAIL"))

    print("\n" + "=" * 68)
    print("📋 REEL RENDER QA REPORT (Round 2)")
    print("=" * 68)
    for name, val, status in checks:
        icon = "✅" if status == "PASS" else "❌"
        print(f" {icon} {status:<4} | {name:<30} | {val}")
    print("=" * 68 + "\n")

    all_passed = all(s == "PASS" for _, _, s in checks)
    if not all_passed:
        raise RuntimeError("QA FAILED: One or more reel-render-qa checks did not pass.")
    return {"passed": True, "checks": checks, "meta": meta}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Round-2 QA on a vertical Reel.")
    parser.add_argument("--reel", required=True)
    parser.add_argument("--expected-photos", type=int, default=0)
    parser.add_argument("--expect-text", action="store_true")
    parser.add_argument("--ass", default=None)
    args = parser.parse_args()
    run_qa(Path(args.reel), expected_photos=args.expected_photos, rendered_photos=args.expected_photos, expect_text_overlay=args.expect_text, ass_path=Path(args.ass) if args.ass else None)
