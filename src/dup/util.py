"""Small formatting and progress helpers shared by the stages."""

import time

_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40, "P": 1 << 50}


def parse_size(text: str) -> int:
    """Parse '100M', '1.5G', '1GiB' or '4096' into bytes. Units are binary (K = 1024)."""
    s = text.strip().upper().removesuffix("B").removesuffix("I")
    unit = s[-1] if s and s[-1] in _UNITS else ""
    number = s[: len(s) - len(unit)]
    try:
        value = float(number)
    except ValueError:
        raise ValueError(f"not a size: {text!r} (examples: 500M, 1G, 1.5T)") from None
    if value < 0:
        raise ValueError(f"size can't be negative: {text!r}")
    return int(value * _UNITS[unit])


def fmt_bytes(n: int | float) -> str:
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        n /= 1024
        if n < 1024:
            return f"{n:.1f} {unit}"
    return f"{n / 1024:.1f} PiB"


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def json_default(value):
    """`default` for json.dump: paths, stored as bytes, are written as text."""
    if isinstance(value, bytes):
        return show_path(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def show_path(path: bytes) -> str:
    """Bytes path to printable text; undecodable bytes appear as \\xNN."""
    return path.decode("utf-8", "backslashreplace")


class Ticker:
    """Answers True at most once per `interval` seconds, for periodic progress lines."""

    def __init__(self, interval: float):
        self.interval = interval
        self.start = time.monotonic()
        self._last = self.start

    def due(self) -> bool:
        now = time.monotonic()
        if self.interval > 0 and now - self._last >= self.interval:
            self._last = now
            return True
        return False

    def elapsed(self) -> float:
        return time.monotonic() - self.start
