"""Footer with the last-updated timestamp."""

from __future__ import annotations

from datetime import datetime

from ..canvas import Canvas
from ..primitives import text_size
from ..theme import BLACK, FOOTER_H, FOOTER_Y, W_PORTRAIT

# Right margin for the battery readout.
_MARGIN = 8


def draw(canvas: Canvas, updated_at: datetime, vbat: float | None = None) -> None:
    d, fonts = canvas.draw, canvas.fonts
    d.line([(0, FOOTER_Y), (W_PORTRAIT, FOOTER_Y)], fill=BLACK, width=1)

    text = f"Aktualizováno: {updated_at.strftime('%d. %m. %Y %H:%M')}"
    tw, th = text_size(d, text, fonts.xs)
    d.text(
        ((W_PORTRAIT - tw) // 2, FOOTER_Y + (FOOTER_H - th) // 2),
        text,
        fill=BLACK,
        font=fonts.xs,
    )

    # Battery voltage, right-aligned; only when the firmware reported it.
    if vbat is not None:
        bat = f"{vbat:.2f} V"
        bw, bh = text_size(d, bat, fonts.xs)
        d.text(
            (W_PORTRAIT - bw - _MARGIN, FOOTER_Y + (FOOTER_H - bh) // 2),
            bat,
            fill=BLACK,
            font=fonts.xs,
        )
