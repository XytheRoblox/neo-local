"""Conservative budget units when a provider does not report token counts."""


def estimate(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))
