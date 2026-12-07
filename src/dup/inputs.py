"""What gets scanned: inputs, which are folders, and the disks they are on.

An input's identity in the index is its path. A folder can be anywhere: on any mounted disk,
or inside a filesystem snapshot that is reachable as a folder.

Nothing here knows one kind of filesystem from another. A scan tells one disk from the next
by the device number `lstat` reports, and only while it runs: the kernel hands those numbers
out again at every boot or replug, so none is kept. What is recorded about an input is
whether its folder was a mount point. If it was and no longer is, or the other way round, what
is there now isn't what was scanned.
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass

from dup import DupError
from dup.util import show_path


class Disks:
    """What dup asks the system about disks. Tests replace it to unplug one."""

    def is_mount(self, path: bytes) -> bool:
        return os.path.ismount(path)


@dataclass(frozen=True)
class Input:
    path: bytes
    mounted: bool  # the folder is a mount point
    excludes: tuple[bytes, ...] | None = None


def plain(target: str | bytes | os.PathLike, disks: Disks) -> Input:
    path = os.path.realpath(os.fsencode(target))
    if not os.path.isdir(path):
        raise DupError(f"not a folder: {show_path(path)}")
    return Input(path=path, mounted=disks.is_mount(path))


def moved(path: bytes) -> bytes | None:
    """Where a stored input's path leads now, if not to itself: the folder, or one above it,
    has been replaced by a symlink since the scan (inputs are stored by their real path)."""
    real = os.path.realpath(path)
    return real if real != path else None


def resolve(targets: Sequence[str], disks: Disks) -> list[Input]:
    found = [plain(t, disks) for t in targets]
    check_overlap(found)
    return found


def within(path: bytes, outer: bytes) -> bool:
    return path == outer or os.path.commonpath([path, outer]) == outer


def check_overlap(new: Sequence[Input], stored: Sequence[bytes] = ()) -> None:
    """No input may lie inside another. `stored` holds the paths already in the index; a new
    input with the same path replaces that input."""
    paths = [i.path for i in new]
    if len(set(paths)) < len(paths):
        dup = next(p for p in paths if paths.count(p) > 1)
        raise DupError(f"{show_path(dup)} is given twice")
    for s in stored:
        real = moved(s)
        for p in paths if real is not None else ():
            if within(p, real) or within(real, p):
                raise DupError(
                    f"{show_path(s)} is in the index and is now a link to {show_path(real)}, so"
                    f" scanning {show_path(p)} would count the same files twice. Run"
                    f" `dup forget {show_path(s)}` first"
                )
    others = [p for p in stored if p not in set(paths)] + paths
    for p in paths:
        for q in others:
            if p != q and (within(p, q) or within(q, p)):
                inner, outer = (p, q) if within(p, q) else (q, p)
                raise DupError(
                    f"{show_path(inner)} is inside {show_path(outer)}; inputs can't overlap."
                    " Scan the outer one only (`dup forget` removes an input you scanned"
                    " before)"
                )
