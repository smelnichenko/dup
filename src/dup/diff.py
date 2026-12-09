"""Folders as sets of content: what one set has that another lacks, and what both have.

`report` lists folders that exist more than once. Here there are two sets of scanned folders,
A and B, and two questions about A's content:

  diff     A minus B: what of A has no copy in B
  common   the intersection: what of A is also in B

Without a B it is everything else in the index, so `diff` then gives the content of A that
exists nowhere else.

A file of A is "in B" when B holds a file with the same content, wherever it is and whatever
it is called. Either set may hold duplicates of its own; they change nothing.

The answer is exact only after a complete `dup hash --all`: then two files are identical
exactly when they have the same full hash, and a file without one has no copy anywhere. The
default hash scope isn't enough, because a file can be in B although its folder has no
duplicate. So `build` refuses until then, unless forced, and forced it counts every file it
can't decide as missing: it can call something missing that is there, never the reverse.

Either answer is listed top-most first. For `diff`: a folder none of whose files is in B is
listed once and not opened. A folder that is partly in B is opened: its missing sub-folders
follow the same rule, and its own missing files are listed one by one, the small ones summed
up. `common` lists the folders that are entirely in B the same way. Every file in the answer
is in exactly one listed item, so the items add up to the total.
"""

import csv
import json
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from dup import DupError, store
from dup.inputs import within
from dup.util import Ticker, fmt_bytes, show_path

logger = logging.getLogger(__name__)


UNDECIDED_SHOWN = 10


@dataclass
class TopFolder:
    path: bytes
    files: int
    bytes: int
    missing_files: int
    missing_bytes: int
    unread: int
    is_set_folder: bool  # one of the folders given as A, not a folder inside one


@dataclass
class Item:
    what: str  # folder (all of it), partly (at --depth), file, files (small ones, summed)
    path: bytes  # for "files": the folder they are in
    files: int
    bytes: int


@dataclass
class DiffReport:
    show: str  # which answer the items give: "missing" (A minus B) or "common"
    by_size: bool  # a preview from file sizes alone: "missing" is certain, "there" is not
    a: list[bytes]
    b: list[bytes] | None  # None: everything else in the index
    files: int
    bytes: int
    missing_files: int
    missing_bytes: int
    there_files: int
    there_bytes: int
    missing_once: int  # missing bytes, counting each content once
    undecided: int
    undecided_examples: list[tuple[bytes, str]]
    forced: bool  # built although `hash --all` wasn't complete
    unhashed: int  # files `hash --all` still has to read
    top: list[TopFolder]
    items: list[Item]
    total_items: int  # of at least min_size, before --limit
    smaller_items: int
    smaller_bytes: int
    min_size: int


def _folders(conn, targets: Sequence[str], side: str) -> list[tuple[bytes, int]]:
    """The scanned folders the user named: (path, depth)."""
    found = []
    for target in targets:
        raw = os.fsencode(target)
        hits = store.find_folders(conn, sorted({os.path.abspath(raw), os.path.realpath(raw)}))
        if not hits:
            raise DupError(
                f"{target} isn't a scanned folder (see `dup status`; a folder inside an"
                " input works too)"
            )
        found.append((hits[0][1], hits[0][2]))
    paths = [p for p, _ in found]
    for p in paths:
        for q in paths:
            if p != q and within(p, q):
                raise DupError(
                    f"{show_path(p)} is inside {show_path(q)}: name the outer one only ({side})"
                )
    return sorted(set(found))


def build(
    conn,
    folders: Sequence[str],
    against: Sequence[str] | None = None,
    *,
    min_size: int,
    limit: int | None = None,
    depth: int | None = None,
    force: bool = False,
    progress: float = 15.0,
    show: str = "missing",
    by_size: bool = False,
) -> DiffReport:
    a = _folders(conn, folders, "the folders compared")
    b = _folders(conn, against, "--against") if against else None
    for pa, _ in a:
        for pb, _ in b or ():
            if within(pa, pb) or within(pb, pa):
                raise DupError(
                    f"{show_path(pa)} and {show_path(pb)} overlap: the two sides must be"
                    " separate folders"
                )
    unhashed = 0 if by_size else store.remaining(conn, all_files=True)
    if unhashed and not force:
        raise DupError(
            f"`dup hash --all` isn't finished ({unhashed:,} files still need a hash), and"
            " without it a file can't be told from its copy. Run it first, or pass --force to"
            " count every undecided file as missing"
        )
    ticker = Ticker(progress)
    try:
        store.prepare_diff(
            conn,
            a,
            b,
            lambda d, m: ticker.due() and logger.info(f"diff: totals, level {m - d} of {m}"),
            by_size,
        )
        (files, size, missing, missing_bytes, there, there_bytes, once,
         undecided) = store.diff_totals(conn)  # fmt: skip
        set_folders = {p for p, _ in a}
        top = [TopFolder(*row, is_set_folder=row[0] in set_folders)
               for row in store.diff_top_folders(conn)]  # fmt: skip
        store.prepare_diff_items(conn, "m" if show == "missing" else "p", depth, min_size)
        items = [Item(*row) for row in store.diff_items(conn, min_size, limit)]
        total_items, smaller_items, smaller_bytes = store.diff_items_summary(conn, min_size)
        examples = store.diff_undecided(conn, UNDECIDED_SHOWN) if undecided else []
    finally:
        store.drop_diff(conn)
    return DiffReport(
        show=show,
        by_size=by_size,
        a=[p for p, _ in a],
        b=[p for p, _ in b] if b else None,
        files=files,
        bytes=size,
        missing_files=missing,
        missing_bytes=missing_bytes,
        there_files=there,
        there_bytes=there_bytes,
        missing_once=once,
        undecided=undecided,
        undecided_examples=examples,
        forced=bool(unhashed),
        unhashed=unhashed,
        top=top,
        items=items,
        total_items=total_items,
        smaller_items=smaller_items,
        smaller_bytes=smaller_bytes,
        min_size=min_size,
    )


def _names(paths: Sequence[bytes]) -> str:
    return ", ".join(show_path(p) for p in paths)


def _state(t: TopFolder, by_size: bool = False) -> str:
    """What is known about a folder. "all there" and "empty" are only said when everything
    below it could be read; by size alone nothing is ever known to be there."""
    unread = f"{t.unread:,} unreadable" if t.unread else ""
    if t.files == 0:
        return unread or "empty"
    if t.missing_files == t.files and not t.unread:
        return "missing"
    if by_size:
        if t.missing_files == 0:
            return "may all be there"
        return f"at least {fmt_bytes(t.missing_bytes)} missing, the rest may be there"
    if t.missing_files == 0:
        return f"the rest is there, {unread}" if unread else "all there"
    there = 100 * (t.bytes - t.missing_bytes) / t.bytes if t.bytes else 0.0
    said = f"{min(there, 99.9):.1f}% there, {fmt_bytes(t.missing_bytes)} missing"
    return f"{said}, {unread}" if unread else said


def write_text(rep: DiffReport, out=None) -> None:
    out = out or sys.stdout
    where = _names(rep.b) if rep.b else "the rest of the index"
    if rep.show == "missing":
        print(f"dup diff: what {_names(rep.a)} has that {where} lacks", file=out)
    else:
        print(f"dup common: what of {_names(rep.a)} is also in {where}", file=out)
    print(
        "A file counts as there when the same content is anywhere on the other side, whatever"
        " its name or place.",
        file=out,
    )
    if rep.by_size:
        print(
            "\nPREVIEW BY SIZE, nothing was compared by content. What is listed as missing is"
            " certain: no file of that size is on the other side. Everything else has a file"
            " of its size there and may or may not be there. Hashing decides.",
            file=out,
        )
    if rep.forced:
        print(
            f"\nNOT EXACT: `dup hash --all` still has {rep.unhashed:,} files to read. Files"
            " it couldn't decide are counted as missing, so some of what counts as missing may"
            " be there after all. Nothing that is missing is shown as there.",
            file=out,
        )
    there = 100 * rep.there_bytes / rep.bytes if rep.bytes else 100.0
    print(
        f"\n{rep.files:,} files ({fmt_bytes(rep.bytes)})."
        f" {'May be there' if rep.by_size else 'There'}: {rep.there_files:,} files,"
        f" {fmt_bytes(rep.there_bytes)} ({there:.1f}% of the bytes)."
        f" {'Certainly missing' if rep.by_size else 'Missing'}: {rep.missing_files:,} files,"
        f" {fmt_bytes(rep.missing_bytes)}"
        + (
            f" ({fmt_bytes(rep.missing_once)} counting each content once)."
            if rep.missing_once != rep.missing_bytes
            else "."
        ),
        file=out,
    )
    if rep.undecided:
        print(
            f"{rep.undecided:,} files or folders couldn't be read, so what they hold is"
            " neither counted as there nor as missing, for example:",
            file=out,
        )
        for path, error in rep.undecided_examples:
            print(f"  {show_path(path)}: {error}", file=out)

    print("\nTop folders", file=out)
    labels = [
        show_path(t.path) if t.is_set_folder else "  " + show_path(os.path.basename(t.path))
        for t in rep.top
    ]
    width = max(map(len, labels), default=0)
    for label, t in zip(labels, rep.top, strict=True):
        print(f"  {label:<{width}}  {fmt_bytes(t.bytes):>10}  {_state(t, rep.by_size)}", file=out)

    count = rep.missing_files if rep.show == "missing" else rep.there_files
    if not count:
        if rep.show != "missing":
            said = "Nothing is there."
        elif rep.by_size:
            said = "Nothing is certainly missing. Whether the rest is there, only hashing tells."
        elif rep.undecided:
            said = (
                f"Nothing that could be read is missing, but {rep.undecided:,} files or folders"
                " couldn't be read."
            )
        else:
            said = "Nothing is missing."
        print(f"\n{said}", file=out)
        return
    heading = "Missing" if rep.show == "missing" else "In both"
    if rep.by_size:
        heading = "Certainly missing"
    print(f"\n{heading}, biggest first", file=out)
    rank_width = len(str(len(rep.items)))
    for rank, item in enumerate(rep.items, 1):
        what = {
            "folder": f"folder  {show_path(item.path)} ({item.files:,} files)",
            "partly": f"part of {show_path(item.path)} ({item.files:,} files)",
            "file": f"file    {show_path(item.path)}",
            "files": f"{item.files:,} smaller files right inside {show_path(item.path)}",
        }[item.what]
        print(f"{rank:>{rank_width}}. {fmt_bytes(item.bytes):>10}  {what}", file=out)
    if len(rep.items) < rep.total_items:
        print(f"\nShowing {len(rep.items)} of {rep.total_items:,} items.", file=out)
    if rep.smaller_items:
        print(
            f"\nAnd {rep.smaller_items:,} items smaller than {fmt_bytes(rep.min_size)},"
            f" {fmt_bytes(rep.smaller_bytes)} together (--min-size 0 lists them).",
            file=out,
        )


def write_json(rep: DiffReport, out=None) -> None:
    out = out or sys.stdout
    data = asdict(rep)
    data["a"] = [show_path(p) for p in rep.a]
    data["b"] = [show_path(p) for p in rep.b] if rep.b else None
    data["undecided_examples"] = [[show_path(p), e] for p, e in rep.undecided_examples]
    for row in data["top"] + data["items"]:
        row["path"] = show_path(row["path"])
    json.dump(data, out, indent=2)
    out.write("\n")


def write_csv(rep: DiffReport, out=None) -> None:
    out = out or sys.stdout
    w = csv.writer(out)
    w.writerow(["what", "path", "files", "bytes"])
    for item in rep.items:
        w.writerow([item.what, show_path(item.path), item.files, item.bytes])
