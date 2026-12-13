import re
from urllib.parse import quote

from app.core.exceptions import ValidationError


def upstream_segment(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) or ".." in value or value == ".":
        raise ValidationError("Invalid upstream identifier")
    return quote(value, safe="")
