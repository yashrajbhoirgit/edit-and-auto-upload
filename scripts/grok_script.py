"""Stage 2B: Grok (xAI) API script generator returning strict reel JSON."""

import argparse
import json
import os
import re
from pathlib import Path

import requests

from helpers import get_logger, retry

ROOT_DIR = Path(__file__).resolve().parent.parent
XAI_URL = "https://api.x.ai/v1/chat/completions"
HOOK_STYLES = ["question", "shocking-fact-from-facts-file", "on-screen-moment"]


def _extract_json(raw: str) -> dict:
    """Parse strict JSON even if wrapped in markdown code fences or <think> tags."""
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.S)
    if fence:
        cleaned = fence.group(1)
    else:
        brace = re.search(r"(\{.*\})", cleaned, flags=re.S)
        if brace:
            cleaned = brace.group(1)
    return json.loads(cleaned)


def generate_reel_script(
    work_dir: Path,
    template_name: str = "donation_emotional",
    brief: str = "",
    hook_style: str | None = None,
    regenerate: bool = False,
) -> Path:
    """Call Grok (xAI) API using transcript + ngo_facts.json + template."""
    logger = get_logger("grok_script", ROOT_DIR / "logs" / "pipeline.log")
    out_path = work_dir / "script.json"

    if out_path.exists() and not regenerate:
        logger.info("Idempotent hit: %s already exists.", out_path)
        return out_path

    api_key = (os.getenv("XAI_API_KEY") or os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key or api_key.startswith("xai-your-") or api_key.startswith("paste-"):
        raise RuntimeError("Missing valid XAI_API_KEY or GROQ_API_KEY in .env")

    # Auto-detect Groq (gsk_...) vs xAI Grok (xai-...)
    if api_key.startswith("gsk_"):
        endpoint_url = "https://api.groq.com/openai/v1/chat/completions"
        model = "openai/gpt-oss-20b"
    else:
        endpoint_url = XAI_URL
        model = os.getenv("GROK_MODEL", "grok-3-mini").strip() or "grok-3-mini"
    facts = json.loads((ROOT_DIR / "config" / "ngo_facts.json").read_text(encoding="utf-8"))
    brand_kit_path = ROOT_DIR / "config" / "ngo_brand_kit.json"
    brand_kit = json.loads(brand_kit_path.read_text(encoding="utf-8")) if brand_kit_path.exists() else {}
    template_path = ROOT_DIR / "config" / "templates" / f"{template_name}.json"
    if not template_path.exists():
        raise FileNotFoundError(f"Template not found: {template_path}")
    template = json.loads(template_path.read_text(encoding="utf-8"))

    transcript_path = work_dir / "transcript.json"
    transcript = json.loads(transcript_path.read_text(encoding="utf-8")) if transcript_path.exists() else {"has_speech": False, "text": "", "language": "en"}

    # Rotate hook style on regenerate
    chosen_hook = hook_style
    if not chosen_hook:
        if out_path.exists() and regenerate:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            prev_style = prev.get("hook_style", HOOK_STYLES[0])
            idx = (HOOK_STYLES.index(prev_style) + 1) % len(HOOK_STYLES) if prev_style in HOOK_STYLES else 0
            chosen_hook = HOOK_STYLES[idx]
        else:
            chosen_hook = HOOK_STYLES[0]

    system_prompt = (
        "You are a senior NGO social media scriptwriter for Your NGO. "
        "Return ONLY valid JSON matching the required schema. No markdown, no extra commentary."
    )

    user_prompt = f"""
Create a vertical Instagram Reel script using ONLY verified facts from `ngo_facts` and the `transcript`/`brief`.

STRICT RULES:
1. NEVER invent statistics, names, rupee amounts, handles, URLs, or locations not present in `ngo_facts`, `ngo_brand_kit`, `transcript`, or `brief`.
2. BRAND KIT ENFORCEMENT: ALWAYS use the exact English spelling "{brand_kit.get('ngo_name_en', 'Your NGO')}", Hindi spelling "{brand_kit.get('ngo_name_hi', 'आपकी संस्था')}", Instagram handle "{brand_kit.get('social_handles', {}).get('instagram', '@your_ngo_handle')}", donation link "{brand_kit.get('donation_link', 'https://your-ngo-website.org/')}", and standard CTA lines from `ngo_brand_kit`. NEVER invent new ones.
3. TEXT CONTENT RULES:
   - Every on-screen line MUST be supported by `ngo_facts.json` or something visible/audible in the scene/brief. Do NOT invent items or claims.
   - Do NOT use a "Before/After" hook unless the footage/brief explicitly shows a before/after transformation.
   - Hook text (0-3s) MUST describe what is actually on screen (max 8 words, ~28 chars/line).
   - Keep each `on_screen_text_timings` line short (max 8 words, <= 50 chars) — one short line per scene.
   - The CTA ("Donate: link in bio | @your_ngo_handle") MUST appear ONLY in the final CTA section (last 2 seconds), NEVER mid-reel.
4. Language: Use Hinglish (Roman Hindi) or Hindi (Devanagari) matching the transcript/footage (default warm Hinglish if no speech).
5. Tone: Warm, dignified, hopeful. NO guilt-tripping, NO fake urgency, NO exaggeration.
6. Hook style MUST be: "{chosen_hook}".
7. Return EXACTLY 15 relevant hashtags (each starting with #).
8. Return STRICT JSON with these exact keys:
{{
  "hook_style": "{chosen_hook}",
  "hook_text": "short punchy 0-3s on-screen text (max 8 words)",
  "problem_line": "3-9s line",
  "emotion_line": "9-16s line",
  "solution_line": "16-22s line",
  "impact_line": "22-27s line using ONLY verified facts",
  "cta_line": "27-30s line: Donate / Share / Follow, link in bio",
  "youtube_title": "Catchy, dignified YouTube Shorts title (max 70 chars, no invented stats)",
  "caption": "warm Instagram caption (2-4 lines) with link in bio CTA",
  "hashtags": ["#NGOFoundation", "...15 total..."],
  "on_screen_text_timings": [
    {{"section": "HOOK", "start": 0.0, "end": 3.0, "text": "..."}},
    {{"section": "PROBLEM", "start": 3.0, "end": 9.0, "text": "..."}},
    {{"section": "EMOTION", "start": 9.0, "end": 16.0, "text": "..."}},
    {{"section": "SOLUTION", "start": 16.0, "end": 22.0, "text": "..."}},
    {{"section": "IMPACT", "start": 22.0, "end": 27.0, "text": "..."}},
    {{"section": "CTA", "start": 27.0, "end": 30.0, "text": "..."}}
  ]
}}

ngo_facts:
{json.dumps(facts, ensure_ascii=False)}

ngo_brand_kit:
{json.dumps(brand_kit, ensure_ascii=False)}

template:
{json.dumps(template, ensure_ascii=False)}

transcript:
{json.dumps({"has_speech": transcript.get("has_speech"), "language": transcript.get("language"), "text": transcript.get("text", "")[:1500]}, ensure_ascii=False)}

optional_brief:
{brief or "Community support and donation awareness clip for Your NGO."}
""".strip()

    def _call_grok() -> dict:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.5,
        }
        if not api_key.startswith("gsk_"):
            payload["response_format"] = {"type": "json_object"}
        resp = requests.post(
            endpoint_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Grok API HTTP {resp.status_code}: {resp.text[:300]}")
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = _extract_json(content)
        required = ["hook_text", "problem_line", "emotion_line", "solution_line", "impact_line", "cta_line", "caption", "hashtags", "on_screen_text_timings"]
        missing = [k for k in required if k not in parsed]
        if missing:
            raise ValueError(f"Grok JSON missing keys: {missing}")
        parsed["hook_style"] = chosen_hook
        parsed["hashtags"] = [str(h) for h in parsed["hashtags"][:15]]
        return parsed

    data = retry(_call_grok, retries=3, delay=2.0, logger=logger)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Grok script generated (hook_style=%s) -> %s", chosen_hook, out_path)
    return out_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate NGO Reel script via Grok (xAI) API.")
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--template", default="donation_emotional", choices=["donation_emotional", "impact_thank_you"])
    parser.add_argument("--brief", default="")
    parser.add_argument("--hook-style", default=None)
    parser.add_argument("--regenerate", action="store_true")
    args = parser.parse_args()

    generate_reel_script(
        Path(args.work_dir),
        template_name=args.template,
        brief=args.brief,
        hook_style=args.hook_style,
        regenerate=args.regenerate,
    )
