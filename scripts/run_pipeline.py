"""End-to-end orchestrator for a single raw NGO video clip."""

import argparse
import json
import os
from pathlib import Path

from approval_bot import send_for_approval
from grok_script import generate_reel_script
from helpers import get_logger, log_run_csv, prepare_job_dir, probe_video
from render_reel import render_reel
from transcribe import transcribe_video

ROOT_DIR = Path(__file__).resolve().parent.parent


def run_job(
    video_path: Path,
    template: str = "donation_emotional",
    brief: str = "",
    consent_verified: bool | None = None,
    notify_telegram: bool = True,
    force: bool = False,
) -> dict:
    """Run all pipeline stages for a video clip and log to runs.csv."""
    logger = get_logger("run_pipeline", ROOT_DIR / "logs" / "pipeline.log")
    if not video_path.exists():
        raise FileNotFoundError(f"Video not found: {video_path}")

    job_id, work_dir, local_src = prepare_job_dir(video_path)
    output_dir = ROOT_DIR / "output_reels" / job_id
    meta = probe_video(local_src)
    logger.info("Job %s | source=%s | meta=%s", job_id, video_path.name, meta)

    transcribe_video(local_src, work_dir, force=force)
    generate_reel_script(work_dir, template_name=template, brief=brief, regenerate=force)

    if consent_verified is None:
        consent_verified = os.getenv("CONSENT_VERIFIED", "false").strip().lower() == "true"

    outputs = render_reel(local_src, work_dir, output_dir, consent_verified=consent_verified, force=force)
    script = json.loads((work_dir / "script.json").read_text(encoding="utf-8"))

    sent = send_for_approval(job_id, output_dir) if notify_telegram else False
    status = "AWAITING_APPROVAL" if sent else "RENDERED_LOCAL"
    log_run_csv(job_id, video_path.name, script.get("hook_style", ""), script.get("caption", ""), status)

    result = {
        "job_id": job_id,
        "status": status,
        "meta": meta,
        "outputs": {k: str(v) for k, v in outputs.items()},
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Your NGO Reel Pipeline.")
    parser.add_argument("--video", required=True, help="Path to raw video file")
    parser.add_argument("--template", default="donation_emotional", choices=["donation_emotional", "impact_thank_you"])
    parser.add_argument("--brief", default="", help="Optional short brief for Grok")
    parser.add_argument("--consent-verified", action="store_true", help="Skip automatic face blur")
    parser.add_argument("--no-telegram", action="store_true", help="Skip sending to Telegram")
    parser.add_argument("--force", action="store_true", help="Force re-run even if outputs exist")
    args = parser.parse_args()

    run_job(
        Path(args.video),
        template=args.template,
        brief=args.brief,
        consent_verified=True if args.consent_verified else None,
        notify_telegram=not args.no_telegram,
        force=args.force,
    )
