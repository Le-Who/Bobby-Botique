"""Text representation shared by the prompt estimator and the typed request constructor."""

from collections.abc import Iterator
from typing import Any

from PIL import Image

from app.utils.image_utils import TaggedImage


def wire_part_text(part: Any) -> str | None:
    """Return provider text, including explicitly empty strings; never turn image bytes into words."""
    if isinstance(part, str):
        return part
    if isinstance(part, dict):
        text = part.get("text")
        if isinstance(text, str):
            return text
    if isinstance(part, (bytes, bytearray, TaggedImage, Image.Image)):
        return None
    text = getattr(part, "text", None)
    return text if isinstance(text, str) and text.strip() else None


def wire_parts(parts: Any) -> list | tuple:
    return parts if isinstance(parts, (list, tuple)) else (parts,)


def visible_wire_texts(parts: Any) -> Iterator[str]:
    for part in wire_parts(parts):
        text = wire_part_text(part)
        if text is not None and text.strip():
            yield text
