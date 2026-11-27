# 🎬 Your NGO — Auto NGO Reel Editor

A lightweight, locally-run pipeline for **Your NGO** ([your-ngo-website.org](https://your-ngo-website.org/)) that turns raw NGO footage into **1080×1920 vertical Instagram Reels** with word-by-word captions, safe-zone text, background music ducking (`-14 LUFS`), consent-aware face blurring, Grok AI scripts, and a **Telegram human-approval gate**.

Optimized for **ASUS TUF F15 (8GB RAM, GTX 1650, i5 10th Gen)** using `faster-whisper` (`base`, `int8`) + FFmpeg + Grok (xAI) API.

---

## 📁 Folder Structure

```
ngo-reel-editor/
├── assets/
│   ├── music/                  ← Drop royalty-free emotional Hindi/instrumental music (.mp3/.wav)
│   ├── fonts/                  ← Optional .ttf fonts (NotoSansDevanagari, Poppins)
│   └── logo.png                ← Your NGO logo for the final 1.5s frame
├── config/
│   ├── ngo_facts.json          ← Verified NGO facts (Grok uses ONLY these)
│   └── templates/
│       ├── donation_emotional.json  ← 6-section 30s template + 3 hook styles
│       └── impact_thank_you.json    ← Donor gratitude template
├── scripts/
│   ├── helpers.py              ← Job IDs, ffprobe, CSV logger, face blur, retries
│   ├── transcribe.py           ← faster-whisper (base/small, int8) word timestamps
│   ├── grok_script.py          ← Grok (xAI) strict JSON script + hook rotation
│   ├── render_reel.py          ← FFmpeg 9:16 renderer, ASS safe-zone captions, -14 LUFS
│   ├── approval_bot.py         ← Telegram Approve / Reject / Regenerate listener
│   └── run_pipeline.py         ← End-to-end single-command orchestrator
├── n8n/
│   └── reel_pipeline.json ← Importable n8n workflow JSON
├── input_videos/               ← Local watch folder (NGO_Raw)
├── work/                       ← Per-job working directory (/work/<job_id>/)
├── output_reels/               ← Final deliverables (reel.mp4, caption.txt, hashtags.txt, thumbnail.jpg)
├── logs/runs.csv               ← Audit log of every run
├── docker-compose.yml          ← Optional Docker n8n setup
├── .env.example                ← Copy to .env and fill in secrets
└── requirements.txt
```

---

## ⚙️ Windows Setup

1. **Install Python dependencies:**
   ```powershell
   cd "c:\Users\yashr\all project\rea(mod)\ngo-reel-editor"
   pip install -r requirements.txt
   ```
2. **Create `.env` from `.env.example`:**
   ```powershell
   copy .env.example .env
   ```
   Fill in your `XAI_API_KEY` (Grok), `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID`.
3. **Add assets (optional but recommended):**
   - Replace `assets/logo.png` with your official Your NGO logo.
   - Drop a royalty-free emotional `.mp3`/`.wav` track into `assets/music/`.
4. **Start n8n (recommended light mode via npm on 8GB RAM, or Docker):**
   - **npm (lightweight):**
     ```powershell
     npx n8n
     ```
   - **Docker (optional):**
     ```powershell
     docker compose up -d
     ```
   Open **http://localhost:5678** → **Import from File** → select `n8n/reel_pipeline.json`.
5. **Start the Telegram Review Gate listener:**
   ```powershell
   python scripts/approval_bot.py --listen
   ```

---

## 🧪 Test Run on a 15s Sample Clip

1. Drop a 15s video into `input_videos/` (or use `input_videos/sample_15s.mp4`).
2. Run the pipeline manually:
   ```powershell
   python scripts/run_pipeline.py --video "input_videos/sample_15s.mp4" --brief "Winter relief distribution drive"
   ```
3. Check `output_reels/<job_id>/` for:
   - `reel.mp4` (1080×1920, 9:16, 30fps, H.264 + AAC, -14 LUFS, 1.5s logo outro)
   - `caption.txt`
   - `hashtags.txt`
   - `thumbnail.jpg`
4. Check `logs/runs.csv` for the logged run!
