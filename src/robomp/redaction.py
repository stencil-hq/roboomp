"""Keeps secrets out of what the console shows: traces, tool calls, errors and logs.

Agents read text an attacker writes, and may be talked into printing a secret.
A `Redactor` replaces every secret robomp holds with `<redacted:SETTING>`, and
also tokens it does not hold but can tell by their shape.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# Shorter values would match ordinary text.
MIN_SECRET_CHARS = 8

_SHAPES = {
    "run token": r"rrt_[0-9a-f]{64}",
    # The dotted tail is a JWT, which newer `ghs_` tokens carry.
    "forge token": r"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}(?:[.-][A-Za-z0-9_-]+)*",
}


def _pattern_for(secret: str) -> str:
    """Matches `secret` as it is, and as JSON text holds it however often it was encoded."""
    parts: list[str] = []
    for char in secret:
        if char.isascii() and (char.isalnum() or char in "-._"):
            parts.append(re.escape(char))
            continue
        plain = r"\\+" if char == "\\" else r"\\*" + re.escape(char)
        units = char.encode("utf-16-be").hex()
        code = "".join(rf"\\+u(?i:{units[i : i + 4]})" for i in range(0, len(units), 4))
        parts.append(f"(?:{plain}|{code})")
    return "".join(parts)


class Redactor:
    """Replaces secrets in text. Compiled once, so share one instead of building it per use."""

    def __init__(self, secrets: Mapping[str, str] | None = None) -> None:
        """`secrets` maps the name of each setting to its value."""
        self._secrets: dict[str, str] = {}
        self.add(secrets or {})

    def add(self, secrets: Mapping[str, str]) -> None:
        """Redact these too. Earlier values stay known, since older text still holds them."""
        for name, value in secrets.items():
            if len(value) >= MIN_SECRET_CHARS:
                self._secrets.setdefault(value, name)
        # Longest first, so that a secret which contains another one goes as a whole.
        known = [(self._secrets[value], _pattern_for(value)) for value in sorted(self._secrets, key=len, reverse=True)]
        patterns = [*known, *_SHAPES.items()]
        # Without groups the search is ten times faster; matches are rare enough to look up their name.
        any_secret = re.compile("|".join(pattern for _, pattern in patterns))
        self._compiled = any_secret, [(name, re.compile(pattern)) for name, pattern in patterns]

    def text(self, text: str) -> str:
        any_secret, patterns = self._compiled

        def marker(match: re.Match[str]) -> str:
            name = next(name for name, pattern in patterns if pattern.fullmatch(match.group()))
            return f"<redacted:{name}>"

        return any_secret.sub(marker, text)

    def value(self, value: Any) -> Any:
        """`value` with every string in it redacted, keys included; what JSON cannot hold becomes a string."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return {self.text(key) if isinstance(key, str) else key: self.value(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.value(item) for item in value]
        if value is None or isinstance(value, bool | int | float):
            return value
        return self.text(str(value))


__all__ = ["MIN_SECRET_CHARS", "Redactor"]
