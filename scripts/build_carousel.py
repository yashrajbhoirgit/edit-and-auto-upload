"""Instagram Carousel Generator (1080x1350 4:5) with Polaroid Frame & Scrapbook Collage styles using Your NGO Brand Kit."""

import argparse
import json
import os
import random
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from helpers import get_logger, make_job_id

ROOT_DIR = Path(__file__).resolve().parent.parent
SLIDE_W, SLIDE_H = 1080, 1350  # Optimal Instagram 4:5 carousel portrait size


def _natural_key(path: Path) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def _load_brand_kit() -> dict:
    p = ROOT_DIR / "config" / "ngo_brand_kit.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _get_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/calibrib.ttf" if bold else "C:/Windows/Fonts/calibri.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    ]
    for fp in candidates:
        if Path(fp).exists():
            return ImageFont.truetype(fp, size)
    return ImageFont.load_default()


def _make_paper_bg(color: tuple[int, int, int] = (247, 241, 230)) -> Image.Image:
    """Create a warm, subtle textured paper/scrapbook background."""
    bg = Image.new("RGBA", (SLIDE_W, SLIDE_H), (*color, 255))
    draw = ImageDraw.Draw(bg)
    rng = random.Random(42)
    for _ in range(1800):
        x = rng.randint(0, SLIDE_W - 1)
        y = rng.randint(0, SLIDE_H - 1)
        delta = rng.randint(-8, 8)
        c = tuple(max(0, min(255, ch + delta)) for ch in color)
        draw.point((x, y), fill=(*c, 255))
    return bg


def _make_polaroid_card(photo_path: Path, card_w: int, photo_h: int, label: str = "", angle: float = 0.0) -> Image.Image:
    """Create a Polaroid frame with contain-fit photo (zero cropping), tape accent, and soft drop shadow."""
    pad = int(card_w * 0.055)
    bottom_pad = int(card_w * 0.17)
    card_h = photo_h + pad + bottom_pad

    card = Image.new("RGBA", (card_w, card_h), (255, 255, 255, 255))
    with Image.open(photo_path) as im:
        im = ImageOps.exif_transpose(im).convert("RGBA")
        inner_w, inner_h = card_w - 2 * pad, photo_h
        # Contain-fit inside Polaroid window over soft neutral mat
        im.thumbnail((inner_w, inner_h), Image.LANCZOS)
        mat = Image.new("RGBA", (inner_w, inner_h), (235, 230, 222, 255))
        mat.paste(im, ((inner_w - im.width) // 2, (inner_h - im.height) // 2), im)
        card.paste(mat, (pad, pad))

    draw = ImageDraw.Draw(card)
    draw.rectangle([pad, pad, card_w - pad - 1, pad + photo_h - 1], outline=(220, 215, 205, 255), width=2)

    if label:
        font = _get_font(max(24, int(card_w * 0.042)), bold=True)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((card_w - tw) // 2, pad + photo_h + int(bottom_pad * 0.28)), label, fill=(45, 45, 55, 255), font=font)

    # Add warm washi-tape strip on top center
    tape_w, tape_h = int(card_w * 0.24), int(card_w * 0.065)
    tape = Image.new("RGBA", (tape_w, tape_h), (245, 158, 11, 185))
    card_with_tape = Image.new("RGBA", (card_w, card_h + tape_h // 2), (0, 0, 0, 0))
    card_with_tape.paste(card, (0, tape_h // 2))
    card_with_tape.paste(tape, ((card_w - tape_w) // 2, 0), tape)

    # Rotate with soft shadow
    rot = card_with_tape.rotate(angle, resample=Image.BICUBIC, expand=True)
    shadow = Image.new("RGBA", rot.size, (0, 0, 0, 0))
    alpha = rot.split()[3]
    shadow.paste((20, 20, 30, 95), (0, 0), alpha)
    shadow = shadow.filter(ImageFilter.GaussianBlur(14))

    canvas = Image.new("RGBA", (rot.width + 24, rot.height + 24), (0, 0, 0, 0))
    canvas.paste(shadow, (14, 16), shadow)
    canvas.paste(rot, (6, 6), rot)
    return canvas


def _add_brand_footer(slide: Image.Image, brand_kit: dict, slide_num: int, total_slides: int) -> None:
    """Stamp clean Your NGO logo badge + handle on bottom-right/left."""
    draw = ImageDraw.Draw(slide)
    handle = brand_kit.get("social_handles", {}).get("instagram", "@your_ngo_handle")
    font = _get_font(28, bold=True)
    draw.text((64, SLIDE_H - 64), f"Your NGO  |  {handle}", fill=(75, 70, 65, 255), font=font)
    page_txt = f"{slide_num}/{total_slides}"
    pw = draw.textbbox((0, 0), page_txt, font=font)[2]
    draw.text((SLIDE_W - pw - 64, SLIDE_H - 64), page_txt, fill=(180, 110, 10, 255), font=font)

    logo_p = ROOT_DIR / brand_kit.get("logo_path", "assets/brand/logo_circle.png")
    if logo_p.exists():
        with Image.open(logo_p).convert("RGBA") as lg:
            lg = lg.resize((88, 88), Image.LANCZOS)
            slide.paste(lg, (SLIDE_W - 148, 44), lg)


def _build_cta_slide(brand_kit: dict, bg_photo: Path | None) -> Image.Image:
    """Final Brand Kit CTA slide matching Your NGO outro design."""
    if bg_photo and bg_photo.exists():
        with Image.open(bg_photo).convert("RGBA") as im:
            im = ImageOps.exif_transpose(im)
            ratio = max(SLIDE_W / im.width, SLIDE_H / im.height)
            im = im.resize((int(im.width * ratio), int(im.height * ratio)), Image.LANCZOS)
            left = (im.width - SLIDE_W) // 2
            top = (im.height - SLIDE_H) // 2
            bg = im.crop((left, top, left + SLIDE_W, top + SLIDE_H)).filter(ImageFilter.GaussianBlur(22))
    else:
        bg = Image.new("RGBA", (SLIDE_W, SLIDE_H), (20, 24, 38, 255))

    overlay = Image.new("RGBA", (SLIDE_W, SLIDE_H), (12, 16, 28, 165))
    slide = Image.alpha_composite(bg, overlay)

    logo_p = ROOT_DIR / brand_kit.get("logo_path", "assets/brand/logo_circle.png")
    if logo_p.exists():
        with Image.open(logo_p).convert("RGBA") as lg:
            lg = lg.resize((280, 280), Image.LANCZOS)
            slide.paste(lg, ((SLIDE_W - 280) // 2, 190), lg)

    draw = ImageDraw.Draw(slide)
    f_big = _get_font(48, bold=True)
    f_brand = _get_font(58, bold=True)
    f_btn = _get_font(44, bold=True)
    f_handle = _get_font(40, bold=True)

    lines = [
        ("Thank you for being", f_big, (255, 255, 255), 530),
        ("the reason they smile", f_big, (255, 255, 255), 595),
        (brand_kit.get("ngo_name_en", "Your NGO"), f_brand, (245, 158, 11), 710),
    ]
    for txt, font, col, y in lines:
        tw = draw.textbbox((0, 0), txt, font=font)[2]
        draw.text(((SLIDE_W - tw) // 2, y), txt, fill=col, font=font)

    # Rounded CTA button
    cta = "Donate: link in bio"
    cw, ch = draw.textbbox((0, 0), cta, font=f_btn)[2:]
    bx1, by1 = (SLIDE_W - cw) // 2 - 44, 835
    bx2, by2 = (SLIDE_W + cw) // 2 + 44, 835 + ch + 38
    draw.rounded_rectangle([bx1, by1, bx2, by2], radius=24, fill=(245, 158, 11, 240))
    draw.text(((SLIDE_W - cw) // 2, by1 + 16), cta, fill=(255, 255, 255), font=f_btn)

    handle = brand_kit.get("social_handles", {}).get("instagram", "@your_ngo_handle")
    hw = draw.textbbox((0, 0), handle, font=f_handle)[2]
    draw.text(((SLIDE_W - hw) // 2, 965), handle, fill=(253, 230, 138), font=f_handle)
    return slide.convert("RGB")


def build_carousel(event_dir: Path, style: str = "mixed", max_slides: int = 8) -> Path:
    """Generate Polaroid & Scrapbook Instagram Carousel slides (1080x1350) from an event folder."""
    logger = get_logger("carousel", ROOT_DIR / "logs" / "pipeline.log")
    brand_kit = _load_brand_kit()
    photos = sorted([p for p in event_dir.iterdir() if p.suffix.lower() in {".jpg", ".jpeg", ".png"}], key=_natural_key)
    if not photos:
        raise RuntimeError(f"No photos found in {event_dir}")

    txt_files = [p for p in event_dir.glob("*.txt") if p.name.upper() != "READY.TXT"]
    job_id = make_job_id(txt_files[0] if txt_files else event_dir) + f"_carousel_{style}"
    out_dir = ROOT_DIR / "output_reels" / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    slides: list[Image.Image] = []
    idx = 0
    angles = [-3.2, 2.5, -2.0, 3.0, -1.8]
    slide_idx = 0

    while idx < len(photos) and len(slides) < max_slides - 1:
        use_scrapbook = (style == "scrapbook") or (style == "mixed" and slide_idx % 2 == 1 and idx + 1 < len(photos))
        bg = _make_paper_bg()

        # Subtle title banner on slide 1
        if slide_idx == 0:
            draw = ImageDraw.Draw(bg)
            title = event_dir.name.replace("_", " ").title()
            f_hdr = _get_font(46, bold=True)
            draw.text((64, 52), title, fill=(30, 35, 50, 255), font=f_hdr)
            draw.rectangle([64, 112, 260, 120], fill=(245, 158, 11, 255))

        if use_scrapbook and idx + 1 < len(photos):
            # Scrapbook collage: 2 tilted Polaroids layered together
            c1 = _make_polaroid_card(photos[idx], card_w=620, photo_h=450, label="", angle=-5.0)
            c2 = _make_polaroid_card(photos[idx + 1], card_w=620, photo_h=450, label="Your NGO", angle=4.5)
            bg.paste(c1, (55, 145), c1)
            bg.paste(c2, (SLIDE_W - c2.width - 45, SLIDE_H - c2.height - 105), c2)
            idx += 2
        else:
            # Hero Polaroid frame
            angle = angles[slide_idx % len(angles)]
            label = "Your NGO" if slide_idx == 0 else "@your_ngo_handle"
            card = _make_polaroid_card(photos[idx], card_w=820, photo_h=720, label=label, angle=angle)
            bg.paste(card, ((SLIDE_W - card.width) // 2, (SLIDE_H - card.height) // 2 + 15), card)
            idx += 1

        slides.append(bg)
        slide_idx += 1

    total = len(slides) + 1
    saved_paths: list[Path] = []
    for i, sl in enumerate(slides, 1):
        _add_brand_footer(sl, brand_kit, i, total)
        out_p = out_dir / f"slide_{i:02d}.jpg"
        sl.convert("RGB").save(out_p, quality=94)
        saved_paths.append(out_p)

    # Final CTA slide
    cta_slide = _build_cta_slide(brand_kit, photos[-1])
    cta_p = out_dir / f"slide_{total:02d}_cta.jpg"
    cta_slide.save(cta_p, quality=94)
    saved_paths.append(cta_p)

    logger.info("Generated %d Instagram Carousel slides in %s", len(saved_paths), out_dir)
    print(json.dumps({"carousel_dir": str(out_dir), "slides": [str(p) for p in saved_paths]}, indent=2))
    return out_dir


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate Instagram Carousel slides (Polaroid / Scrapbook).")
    parser.add_argument("--folder", required=True, help="Event folder with photos")
    parser.add_argument("--style", default="mixed", choices=["polaroid", "scrapbook", "mixed"])
    parser.add_argument("--max-slides", type=int, default=8)
    args = parser.parse_args()
    build_carousel(Path(args.folder), style=args.style, max_slides=args.max_slides)
