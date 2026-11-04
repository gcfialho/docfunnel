"""Token estimate shared by providers that report no usage, chunking and the ask eval."""

from __future__ import annotations


def estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 characters per token) for providers that do not report usage."""
    return max(1, round(len(text) / 4))
