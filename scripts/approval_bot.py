"""Stage 4: Telegram Review Gate (Approve / Reject / Regenerate) + Optional IG/YT Publish."""

import argparse
import html
import json
import os
import shutil
import time
from pathlib import Path

import requests

from grok_script import generate_reel_script
from helpers import get_logger, log_run_csv, retry
from render_reel import render_reel

ROOT_DIR = Path(__file__).resolve().parent.parent


def send_for_approval(job_id: str, output_dir: Path) -> bool:
    """Send rendered reel.mp4 + caption to Telegram with Approve / Reject / Regenerate buttons."""
    logger = get_logger("approval_bot", ROOT_DIR / "logs" / "pipeline.log")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or token.startswith("your-"):
        logger.warning("Telegram credentials not configured; skipping Telegram send for job %s.", job_id)
        return False

    reel_path = output_dir / "reel.mp4"
    caption_text = (output_dir / "caption.txt").read_text(encoding="utf-8")[:950]
    api_url = f"https://api.telegram.org/bot{token}"

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ Approve", "callback_data": f"approve:{job_id}"},
                {"text": "❌ Reject", "callback_data": f"reject:{job_id}"},
            ],
            [{"text": "🔄 Regenerate Hook", "callback_data": f"regen:{job_id}"}],
        ]
    }

    def _upload():
        with open(reel_path, "rb") as vf:
            r = requests.post(
                f"{api_url}/sendVideo",
                data={
                    "chat_id": chat_id,
                    "caption": f"🎬 <b>Your NGO Reel Ready</b>\nJob: <code>{job_id}</code>\n\n{html.escape(caption_text)}",
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(keyboard),
                },
                files={"video": vf},
                timeout=120,
            )
        if r.status_code != 200 or not r.json().get("ok"):
            raise RuntimeError(f"Telegram sendVideo failed: {r.text[:300]}")
        return r

    try:
        retry(_upload, retries=3, delay=3.0, logger=logger)
    except Exception as exc:
        logger.error("Telegram sendVideo failed after retries: %s", exc)
        return False

    logger.info("Sent job %s to Telegram for human approval.", job_id)
    return True


def _publish_optional(job_id: str, output_dir: Path, logger) -> str:
    """Copy to approved folder and optionally publish via IG Graph / YouTube API if enabled."""
    approved_dir = ROOT_DIR / "output_reels" / "NGO_Approved" / job_id
    approved_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("reel.mp4", "caption.txt", "hashtags.txt", "thumbnail.jpg"):
        src = output_dir / fname
        if src.exists():
            shutil.copy2(src, approved_dir / fname)

    auto_pub = os.getenv("ENABLE_AUTO_PUBLISH", "false").strip().lower() == "true"
    if not auto_pub:
        return (
            f"✅ Approved! Saved to NGO_Approved/{job_id}.\n"
            f"Auto-publish is disabled—post manually and add a trending Hindi audio in-app!"
        )

    # Publish to Instagram Reels & YouTube Shorts when ENABLE_AUTO_PUBLISH=true
    from publish import publish_approved_reel
    pub_report = publish_approved_reel(job_id, approved_dir)
    return f"✅ Approved! Saved to NGO_Approved/{job_id}.\n\n{pub_report}"


def _process_ready_subfolders(logger) -> None:
    """Scan input_videos/*/ for READY.txt (never trigger on individual media files) and move to NGO_Done."""
    from build_event_montage import run_event_folder
    watch_root = ROOT_DIR / "input_videos"
    if not watch_root.exists():
        return
    for sub in sorted(watch_root.iterdir()):
        if not sub.is_dir() or sub.name.lower() == "ngo_done":
            continue
        if (sub / "READY.txt").exists() or (sub / "ready.txt").exists():
            logger.info("Found READY.txt in %s -> starting reel job...", sub.name)
            try:
                run_event_folder(sub, move_to_done=True)
            except Exception as exc:
                logger.error("READY.txt job failed for %s: %s", sub.name, exc)


def _maybe_run_weekly_cleanup(logger) -> None:
    """Run weekly NGO_Done cleanup once every 7 days when CLEANUP=true."""
    from datetime import datetime, timezone
    from cleanup_ngo_done import run_cleanup
    stamp = ROOT_DIR / "logs" / "last_cleanup.txt"
    if stamp.exists():
        try:
            last_dt = datetime.fromisoformat(stamp.read_text(encoding="utf-8").strip().replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - last_dt).days < 7:
                return
        except ValueError:
            pass
    run_cleanup(dry_run=False)


def listen_for_decisions() -> None:
    """Long-poll Telegram for Approve/Reject/Regenerate + 'make reel' commands, and watch READY.txt."""
    logger = get_logger("approval_bot", ROOT_DIR / "logs" / "pipeline.log")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in .env")

    api_url = f"https://api.telegram.org/bot{token}"
    offset = 0
    logger.info("Listening for Telegram decisions, 'make reel' commands, and READY.txt subfolders...")

    while True:
        try:
            _process_ready_subfolders(logger)
            _maybe_run_weekly_cleanup(logger)
            r = requests.get(
                f"{api_url}/getUpdates",
                params={"offset": offset + 1, "timeout": 10, "allowed_updates": ["callback_query", "message"]},
                timeout=20,
            )
            if r.status_code != 200:
                time.sleep(3)
                continue

            for upd in r.json().get("result", []):
                offset = upd["update_id"]

                # Handle "make reel" text trigger from Telegram
                msg = upd.get("message")
                if msg and str(msg.get("chat", {}).get("id", "")) == chat_id:
                    txt = (msg.get("text") or "").strip()
                    if txt.lower().startswith("make reel"):
                        from build_event_montage import run_event_folder
                        arg_name = txt[9:].strip()
                        watch_root = ROOT_DIR / "input_videos"
                        subs = [d for d in watch_root.iterdir() if d.is_dir() and d.name.lower() != "ngo_done"]
                        target = next((d for d in subs if d.name.lower() == arg_name.lower()), None) if arg_name else (max(subs, key=lambda d: d.stat().st_mtime) if subs else None)
                        if not target:
                            requests.post(f"{api_url}/sendMessage", json={"chat_id": chat_id, "text": "⚠️ No pending subfolder found in input_videos/."}, timeout=10)
                        else:
                            requests.post(f"{api_url}/sendMessage", json={"chat_id": chat_id, "text": f"🎬 Starting reel job for folder: {target.name}..."}, timeout=10)
                            try:
                                run_event_folder(target, move_to_done=True)
                            except Exception as exc:
                                requests.post(f"{api_url}/sendMessage", json={"chat_id": chat_id, "text": f"❌ Failed for {target.name}: {exc}"}, timeout=10)
                    continue

                cb = upd.get("callback_query")
                if not cb:
                    continue
                data = cb.get("data", "")
                cb_id = cb["id"]
                if ":" not in data:
                    continue
                action, job_id = data.split(":", 1)

                work_dir = ROOT_DIR / "work" / job_id
                output_dir = ROOT_DIR / "output_reels" / job_id
                script_path = work_dir / "script.json"
                script = json.loads(script_path.read_text(encoding="utf-8")) if script_path.exists() else {}

                if action == "approve":
                    # Answer callback immediately so button doesn't show loading spinner during upload
                    requests.post(f"{api_url}/answerCallbackQuery",
                        json={"callback_query_id": cb_id, "text": "⏳ Publishing... please wait!"}, timeout=5)
                    requests.post(f"{api_url}/sendMessage",
                        json={"chat_id": chat_id, "text": f"⏳ Approved <code>{job_id}</code>! Saving & publishing to Instagram + YouTube Shorts...", "parse_mode": "HTML"}, timeout=10)
                    try:
                        msg = _publish_optional(job_id, output_dir, logger)
                        log_run_csv(job_id, job_id, script.get("hook_style", ""), script.get("caption", ""), "APPROVED")
                        requests.post(f"{api_url}/sendMessage", json={"chat_id": chat_id, "text": msg}, timeout=10)
                    except Exception as exc:
                        requests.post(f"{api_url}/sendMessage", json={"chat_id": chat_id, "text": f"❌ Publish failed: {exc}"}, timeout=10)

                elif action == "reject":
                    log_run_csv(job_id, job_id, script.get("hook_style", ""), script.get("caption", ""), "REJECTED")
                    requests.post(f"{api_url}/answerCallbackQuery", json={"callback_query_id": cb_id, "text": "❌ Rejected."}, timeout=5)
                    requests.post(f"{api_url}/sendMessage", json={"chat_id": chat_id, "text": f"❌ Job {job_id} rejected and logged."}, timeout=10)

                elif action == "regen":
                    requests.post(f"{api_url}/answerCallbackQuery", json={"callback_query_id": cb_id, "text": "🔄 Regenerating with new hook..."}, timeout=5)
                    montage_file = work_dir / "montage.mp4"
                    source_files = [montage_file] if montage_file.exists() else list(work_dir.glob("source.*"))
                    if source_files:
                        generate_reel_script(work_dir, regenerate=True)
                        consent = os.getenv("CONSENT_VERIFIED", "false").strip().lower() == "true"
                        burn = os.getenv("BURN_CAPTIONS", "true").strip().lower() == "true"
                        render_reel(source_files[0], work_dir, output_dir, consent_verified=consent, burn_captions=burn, force=True)
                        new_script = json.loads((work_dir / "script.json").read_text(encoding="utf-8"))
                        log_run_csv(job_id, source_files[0].name, new_script.get("hook_style", ""), new_script.get("caption", ""), "REGENERATED")
                        send_for_approval(job_id, output_dir)
        except Exception as exc:
            logger.error("Polling error: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Telegram Review Gate for Your NGO Reels.")
    parser.add_argument("--listen", action="store_true", help="Listen continuously for Telegram button clicks")
    args = parser.parse_args()
    if args.listen:
        listen_for_decisions()
