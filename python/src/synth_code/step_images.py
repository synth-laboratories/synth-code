"""The picture a settled tool call may carry on a provider route that accepts images."""

from __future__ import annotations

from collections.abc import Mapping

__all__ = ["PNG_URL_PREFIX", "is_picture_output"]

PNG_URL_PREFIX = "data:image/png;base64,"


def is_picture_output(output: object) -> bool:
    """Exactly what the runtime writes: the call's text, then one inline PNG. Never a remote URL."""
    if not isinstance(output, list) or len(output) != 2:
        return False
    text, image = output
    if not isinstance(text, Mapping) or not isinstance(image, Mapping):
        return False
    url = image.get("image_url")
    return (
        text.keys() == {"type", "text"}
        and text["type"] == "input_text"
        and isinstance(text["text"], str)
        and image.keys() == {"type", "image_url"}
        and image["type"] == "input_image"
        and isinstance(url, str)
        and url.startswith(PNG_URL_PREFIX)
        and len(url) > len(PNG_URL_PREFIX)
    )
