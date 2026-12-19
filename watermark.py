"""Watermark roll/build screenshots with the server invite."""

import io
import math

from PIL import Image, ImageDraw, ImageFont, ImageOps

DIAGONAL_TEXT = "discord.gg/bestinslots"
DIAGONAL_COLOR = (128, 128, 128)  # gray
DIAGONAL_OPACITY = 0.3


def _draw_diagonal(
    overlay: Image.Image, text: str, color: tuple[int, int, int], opacity: float
) -> None:
    """Draw the text along the image's diagonal, as large as it fits."""
    width, height = overlay.size
    angle = math.degrees(math.atan2(height, width))
    probe = ImageFont.load_default(size=100)
    box = probe.getbbox(text)
    probe_width, probe_height = box[2] - box[0], box[3] - box[1]
    # Largest size whose rotated bounding box still fits the image. Along the
    # diagonal the rotated box is W*width/diag + H*height/diag wide and
    # W*height/diag + H*width/diag tall.
    diagonal = math.hypot(width, height)
    font_size = max(
        10,
        int(
            min(
                width * diagonal * 100 / (probe_width * width + probe_height * height),
                height * diagonal * 100 / (probe_width * height + probe_height * width),
            )
        ),
    )
    font = ImageFont.load_default(size=font_size)
    box = font.getbbox(text)
    layer = Image.new("RGBA", (box[2] - box[0], box[3] - box[1]), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text(
        (-box[0], -box[1]), text, font=font, fill=(*color, round(255 * opacity))
    )
    rotated = layer.rotate(angle, expand=True, resample=Image.BICUBIC)
    overlay.alpha_composite(
        rotated, ((width - rotated.width) // 2, (height - rotated.height) // 2)
    )


def apply_watermark(data: bytes) -> bytes:
    """Return the image as PNG with the diagonal server invite watermark."""
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGBA")
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    _draw_diagonal(overlay, DIAGONAL_TEXT, DIAGONAL_COLOR, DIAGONAL_OPACITY)
    out = io.BytesIO()
    Image.alpha_composite(image, overlay).save(out, format="PNG")
    return out.getvalue()
