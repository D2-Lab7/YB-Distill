"""2x2 Contact Sheet composer with high-contrast #NN [MM:SS] corner badges to save VLM tokens."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from corpus_factory.media.base import KeyframeRecord
from corpus_factory.models import format_timestamp


def _get_badge_font(size: int = 24) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in ("arial.ttf", "DejaVuSans-Bold.ttf", "msyh.ttc"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def compose_2x2_contact_sheets(
    keyframes: list[KeyframeRecord],
    out_dir: Path,
    *,
    cell_width: int = 640,
    cell_height: int = 360,
    padding: int = 12,
    jpeg_quality: int = 86,
) -> list[Path]:
    """Pack consecutive keyframes into 2x2 contact sheets with numbered timestamp badges."""
    if not keyframes:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("sheet_*.jpg"):
        old.unlink()

    font = _get_badge_font(22)
    sheets: list[Path] = []
    sheet_w = cell_width * 2 + padding * 3
    sheet_h = cell_height * 2 + padding * 3

    for sheet_idx, start in enumerate(range(0, len(keyframes), 4), start=1):
        chunk = keyframes[start : start + 4]
        canvas = Image.new("RGB", (sheet_w, sheet_h), color=(20, 24, 30))
        draw = ImageDraw.Draw(canvas)

        for pos, kf in enumerate(chunk):
            row = pos // 2
            col = pos % 2
            x0 = padding + col * (cell_width + padding)
            y0 = padding + row * (cell_height + padding)

            with Image.open(kf.path) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((cell_width, cell_height), Image.Resampling.LANCZOS)
                ox = x0 + (cell_width - rgb.width) // 2
                oy = y0 + (cell_height - rgb.height) // 2
                canvas.paste(rgb, (ox, oy))

            badge = f"#{kf.index:02d} [{format_timestamp(kf.timestamp_sec)}]"
            bbox = draw.textbbox((0, 0), badge, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            bx0, by0 = x0 + 8, y0 + 8
            bx1, by1 = bx0 + tw + 16, by0 + th + 10
            draw.rectangle((bx0, by0, bx1, by1), fill=(12, 16, 22), outline=(250, 204, 21), width=2)
            draw.text((bx0 + 8, by0 + 4), badge, fill=(255, 255, 255), font=font)

        dest = out_dir / f"sheet_{sheet_idx:02d}.jpg"
        canvas.save(dest, format="JPEG", quality=jpeg_quality)
        sheets.append(dest)
    return sheets
