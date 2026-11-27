"""Weekly Safe Cleanup (CLEANUP=true by default): Move >30-day approved NGO_Done folders to Trash (never permanent delete)."""

import argparse
import csv
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from helpers import get_logger

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(dotenv_path=ROOT_DIR / ".env", override=True)


def _get_approved_dates() -> dict[str, datetime]:
    """Read logs/runs.csv and return latest APPROVED timestamp per job_id / source_file."""
    csv_path = ROOT_DIR / "logs" / "runs.csv"
    approved: dict[str, datetime] = {}
    if not csv_path.exists():
        return approved

    with open(csv_path, "r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if (row.get("status") or "").strip().upper() != "APPROVED":
                continue
            ts_str = (row.get("timestamp") or "").strip()
            if not ts_str:
                continue
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            jid = (row.get("job_id") or "").strip()
            src = (row.get("source_file") or "").strip()
            for key in (jid, src):
                if key and (key not in approved or dt > approved[key]):
                    approved[key] = dt
    return approved


def _is_protected(folder: Path) -> bool:
    """Skip any folder containing KEEP or KEEP.txt (case-insensitive)."""
    for item in folder.iterdir():
        if item.is_file() and item.name.upper() in {"KEEP", "KEEP.TXT"}:
            return True
    return False


def _final_outputs_exist(job_id: str) -> bool:
    """Confirm final reel.mp4 and caption.txt still exist before trashing source folder."""
    for base in (ROOT_DIR / "output_reels" / "NGO_Approved" / job_id, ROOT_DIR / "output_reels" / job_id):
        if (base / "reel.mp4").is_file() and (base / "caption.txt").is_file():
            return True
    return False


def _move_to_windows_recycle_bin(folder: Path) -> None:
    """Send local folder to Windows Recycle Bin (recoverable Trash, never permanent delete)."""
    ps_cmd = (
        f"Add-Type -AssemblyName Microsoft.VisualBasic; "
        f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('{folder.resolve()}', 'OnlyErrorDialogs', 'SendToRecycleBin')"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True, check=True)


def _trash_drive_folders(approved_dates: dict[str, datetime], cutoff: datetime, dry_run: bool, logger) -> list[str]:
    """Optional: move >30-day NGO_Done folders on Google Drive to Drive TRASH (trashed=True)."""
    done_folder_id = os.getenv("GDRIVE_DONE_FOLDER_ID", "").strip()
    token_path = ROOT_DIR / "config" / "drive_token.json"
    if not done_folder_id or not token_path.exists():
        return []

    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(token_path), ["https://www.googleapis.com/auth/drive"])
    drive = build("drive", "v3", credentials=creds)

    q = f"'{done_folder_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false"
    folders = drive.files().list(q=q, fields="files(id,name)").execute().get("files", [])
    removed = []

    for fld in folders:
        fid, fname = fld["id"], fld["name"]
        # Check for KEEP / KEEP.txt inside Drive folder
        keep_q = f"'{fid}' in parents and (name='KEEP' or name='KEEP.txt') and trashed=false"
        if drive.files().list(q=keep_q, fields="files(id)").execute().get("files"):
            logger.info("[Drive] Protected by KEEP: %s", fname)
            continue

        matched_jid = next((k for k in approved_dates if k == fname or k.startswith(fname)), None)
        if not matched_jid or approved_dates[matched_jid] >= cutoff:
            continue
        if not _final_outputs_exist(matched_jid):
            logger.warning("[Drive] Skipping %s: final reel/caption missing.", fname)
            continue

        if not dry_run:
            drive.files().update(fileId=fid, body={"trashed": True}).execute()
        removed.append(f"Drive: {fname}")
        logger.info("[Drive] Moved to Drive Trash: %s", fname)
    return removed


def run_cleanup(dry_run: bool = False, force: bool = False) -> list[str]:
    """Run safe weekly cleanup on NGO_Done only (local + optional Drive)."""
    logger = get_logger("cleanup", ROOT_DIR / "logs" / "pipeline.log")
    if os.getenv("CLEANUP", "true").strip().lower() != "true" and not force:
        logger.info("CLEANUP=false in .env -> skipping.")
        return []

    done_dir = ROOT_DIR / "input_videos" / "NGO_Done"
    done_dir.mkdir(parents=True, exist_ok=True)

    approved_dates = _get_approved_dates()
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    removed: list[str] = []

    # 1. Local NGO_Done folders ONLY (never touch NGO_Raw or anything outside NGO_Done)
    for sub in sorted(done_dir.iterdir()):
        if not sub.is_dir():
            continue
        if _is_protected(sub):
            logger.info("[Local] Protected by KEEP: %s", sub.name)
            continue

        # Match job_id from runs.csv (never use filesystem file dates)
        txt_files = [p for p in sub.glob("*.txt") if p.name.upper() != "READY.TXT"]
        from helpers import make_job_id
        candidate_jid = make_job_id(txt_files[0] if txt_files else sub)
        approved_dt = approved_dates.get(candidate_jid) or approved_dates.get(sub.name)

        if not approved_dt:
            logger.info("[Local] Skipping %s: no APPROVED date in job log.", sub.name)
            continue
        if approved_dt >= cutoff:
            logger.info("[Local] Skipping %s: approved %s (< 30 days ago).", sub.name, approved_dt.date())
            continue
        if not _final_outputs_exist(candidate_jid):
            logger.warning("[Local] Skipping %s: final reel.mp4 / caption.txt not found.", sub.name)
            continue

        if not dry_run:
            _move_to_windows_recycle_bin(sub)
        removed.append(f"Local: {sub.name} (approved {approved_dt.date()})")
        logger.info("[Local] Moved to Recycle Bin (Trash): %s", sub.name)

    # 2. Optional Google Drive NGO_Done folders
    removed.extend(_trash_drive_folders(approved_dates, cutoff, dry_run, logger))

    # 3. Notify on Telegram
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id and not dry_run and removed:
        msg = "🧹 <b>Weekly NGO_Done Cleanup</b>\nMoved to Trash (>30 days since approval):\n\n" + "\n".join(f"• {r}" for r in removed)
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"}, timeout=10)

    (ROOT_DIR / "logs" / "last_cleanup.txt").write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    logger.info("Cleanup complete. Removed count: %d", len(removed))
    return removed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Weekly safe cleanup for NGO_Done folders (>30 days).")
    parser.add_argument("--dry-run", action="store_true", help="Preview what would be trashed without moving anything")
    parser.add_argument("--force", action="store_true", help="Run even if CLEANUP=false")
    args = parser.parse_args()
    res = run_cleanup(dry_run=args.dry_run, force=args.force)
    print("Cleanup result:", res)
