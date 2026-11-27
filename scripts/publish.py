"""Auto-publish approved NGO Reels to Instagram Reels (Graph API resumable upload) & YouTube Shorts (Data API v3)."""

import os
import time
from pathlib import Path

import requests

from helpers import get_logger, retry

ROOT_DIR = Path(__file__).resolve().parent.parent


def publish_to_instagram(reel_path: Path, caption_text: str, logger) -> str:
    """Upload a local reel.mp4 to Instagram Reels using Graph API v21.0 Resumable Upload."""
    ig_user_id = os.getenv("IG_USER_ID", "").strip()
    ig_token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    if not ig_user_id or not ig_token or not ig_user_id.isdigit():
        return "⏭️ Instagram: skipped (valid numeric IG_USER_ID / IG_ACCESS_TOKEN not set in .env)"

    graph_base = "https://graph.facebook.com/v21.0"

    # 1. Create resumable REELS container
    def _create_container() -> str:
        r = requests.post(
            f"{graph_base}/{ig_user_id}/media",
            data={
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": caption_text[:2200],
                "access_token": ig_token,
            },
            timeout=30,
        )
        if r.status_code != 200:
            raise RuntimeError(f"IG container create failed ({r.status_code}): {r.text[:300]}")
        return r.json()["id"]

    container_id = retry(_create_container, retries=3, delay=2.0, logger=logger)
    file_size = reel_path.stat().st_size

    # 2. Upload local MP4 bytes directly to rupload.facebook.com
    def _upload_bytes() -> None:
        with open(reel_path, "rb") as f:
            r = requests.post(
                f"https://rupload.facebook.com/ig-api-upload/v21.0/{container_id}",
                headers={
                    "Authorization": f"OAuth {ig_token}",
                    "offset": "0",
                    "file_size": str(file_size),
                },
                data=f,
                timeout=180,
            )
        if r.status_code not in (200, 201):
            raise RuntimeError(f"IG upload failed ({r.status_code}): {r.text[:300]}")

    retry(_upload_bytes, retries=2, delay=3.0, logger=logger)

    # 3. Poll container status until FINISHED
    for _ in range(20):
        st = requests.get(
            f"{graph_base}/{container_id}",
            params={"fields": "status_code", "access_token": ig_token},
            timeout=15,
        )
        code = st.json().get("status_code") if st.status_code == 200 else None
        if code == "FINISHED":
            break
        if code == "ERROR":
            raise RuntimeError(f"IG processing error: {st.text[:300]}")
        time.sleep(5)

    # 4. Publish container
    pub = requests.post(
        f"{graph_base}/{ig_user_id}/media_publish",
        data={"creation_id": container_id, "access_token": ig_token},
        timeout=30,
    )
    if pub.status_code != 200:
        raise RuntimeError(f"IG publish failed ({pub.status_code}): {pub.text[:300]}")

    media_id = pub.json().get("id", "")
    logger.info("Published to Instagram Reels! media_id=%s", media_id)
    return f"✅ Instagram Reels: Published (ID: {media_id})"


def publish_to_youtube(reel_path: Path, title: str, description: str, logger) -> str:
    """Upload a local reel.mp4 as a YouTube Short via YouTube Data API v3."""
    secrets_rel = os.getenv("YT_CLIENT_SECRETS_PATH", "").strip()
    if not secrets_rel:
        return "⏭️ YouTube Shorts: skipped (YT_CLIENT_SECRETS_PATH not set in .env)"

    secrets_path = Path(secrets_rel) if Path(secrets_rel).is_absolute() else (ROOT_DIR / secrets_rel)
    if not secrets_path.exists():
        return f"⏭️ YouTube Shorts: skipped (missing {secrets_path})"

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    scopes = ["https://www.googleapis.com/auth/youtube.upload"]
    token_path = ROOT_DIR / "config" / "yt_token.json"
    creds = Credentials.from_authorized_user_file(str(token_path), scopes) if token_path.exists() else None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), scopes)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    youtube = build("youtube", "v3", credentials=creds)
    short_title = (title.strip()[:85] + " #Shorts").strip()
    body = {
        "snippet": {
            "title": short_title,
            "description": f"{description.strip()}\n\n#Shorts #NGOFoundation",
            "categoryId": "29",  # Nonprofits & Activism
        },
        "status": {"privacyStatus": os.getenv("YT_PRIVACY", "public").strip() or "public"},
    }

    media = MediaFileUpload(str(reel_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()

    vid_id = resp.get("id", "")
    # Upload custom branded thumbnail if present
    thumb_path = reel_path.parent / "thumbnail.jpg"
    if vid_id and thumb_path.exists():
        try:
            youtube.thumbnails().set(videoId=vid_id, media_body=MediaFileUpload(str(thumb_path))).execute()
        except Exception as thumb_err:
            logger.warning("Custom YouTube thumbnail skipped (channel verification may be needed): %s", thumb_err)
    logger.info("Published to YouTube Shorts! https://youtube.com/shorts/%s", vid_id)
    return f"✅ YouTube Shorts: https://youtube.com/shorts/{vid_id}"


def publish_approved_reel(job_id: str, approved_dir: Path) -> str:
    """Publish an approved reel to Instagram Reels and YouTube Shorts."""
    logger = get_logger("publish", ROOT_DIR / "logs" / "pipeline.log")
    reel_path = approved_dir / "reel.mp4"
    caption_path = approved_dir / "caption.txt"
    title_path = approved_dir / "title.txt"
    caption_text = caption_path.read_text(encoding="utf-8") if caption_path.exists() else "Your NGO | @your_ngo_handle"
    title_line = title_path.read_text(encoding="utf-8").strip() if title_path.exists() else (caption_text.splitlines()[0] if caption_text.splitlines() else "Your NGO")

    results = []
    for label, fn in (
        ("Instagram", lambda: publish_to_instagram(reel_path, caption_text, logger)),
        ("YouTube", lambda: publish_to_youtube(reel_path, title_line, caption_text, logger)),
    ):
        try:
            results.append(fn())
        except Exception as exc:
            logger.error("%s publish error: %s", label, exc)
            results.append(f"❌ {label} failed: {exc}")

    return "\n".join(results)
