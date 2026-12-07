"""Stage 4: group directories with equal signatures and rank the groups by space freed.

Groups don't overlap. Picture deleting all but one copy of every group, larger copies
first: copies nested inside a copy that's already being deleted don't count again. So a group
whose copies all sit inside the extra copies of a bigger group isn't listed at all, and the
freed totals add up without counting anything twice.

Members are decided in order of path length, so a directory's ancestors are always decided
before it. In each group the first surviving member (shortest path, then alphabetical) is the
kept copy; the other survivors are the extra copies. A member below an extra copy of another
group is "covered": it's listed as such but frees nothing more.

"Freed" is what deleting the extra copies would release: the allocated size of the distinct
inodes across the surviving copies, minus the largest single copy. Copies that share inodes
through hardlinks free little or nothing, and are counted but not listed. It is computed for
all groups at once in DuckDB: one recursive query collects the files under every copy.
"""

import csv
import json
import os
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field

from dup import store
from dup.store import get_meta
from dup.util import fmt_bytes, show_path


@dataclass
class Group:
    paths: list[bytes]  # surviving copies; the first is the one to keep
    files: int  # per copy
    bytes: int  # apparent size per copy
    alloc: int  # allocated size per copy (hardlinks counted per link)
    freed: int
    covered: list[bytes] = field(default_factory=list)  # copies inside other groups' extras


@dataclass
class InputInfo:
    path: bytes
    scanned_at: str
    files: int
    bytes: int

    def describe(self) -> str:
        return f"scanned {self.scanned_at}"


def load_inputs(conn) -> list[InputInfo]:
    return [InputInfo(*row) for row in store.load_inputs(conn)]


@dataclass
class Report:
    inputs: list[InputInfo]
    with_names: bool
    min_size: int
    groups: list[Group]
    total_groups: int  # before --limit
    hardlinked_groups: int


def _inside_any(path: bytes, dirs: set[bytes]) -> bool:
    parent = os.path.dirname(path)
    while parent != path:
        if parent in dirs:
            return True
        path, parent = parent, os.path.dirname(parent)
    return False


def build(conn, *, min_size: int, limit: int | None = None) -> Report:
    store.require_signatures(conn)
    inputs = load_inputs(conn)
    threshold = max(min_size, 1)

    # Upper bound on what a group can free, to skip small groups early.
    rows = store.duplicate_candidates(conn, threshold)
    stats: dict[bytes, tuple[int, int, int]] = {}  # path -> (files, bytes, alloc)
    ids: dict[bytes, int] = {}
    members: list[tuple[bytes, str]] = []  # (path, sig)
    for path, sig, dir_id, files, size, alloc in rows:
        stats[path] = (files, size, alloc)
        ids[path] = dir_id
        members.append((path, sig))
    members.sort(key=lambda m: (len(m[0]), m[0]))

    extras: set[bytes] = set()  # copies to delete; everything below them is covered
    survivors: dict[bytes, list[bytes]] = defaultdict(list)
    covered: dict[bytes, list[bytes]] = defaultdict(list)
    for path, sig in members:
        if _inside_any(path, extras):
            covered[sig].append(path)
            continue
        if survivors[sig]:
            extras.add(path)
        survivors[sig].append(path)

    worth: list[tuple[str, list[bytes], tuple[int, int, int]]] = []
    for sig, paths in survivors.items():
        if len(paths) < 2:
            continue  # every other copy is inside an extra copy of a bigger group
        biggest = max((stats[p] for p in paths), key=lambda s: s[2])
        if biggest[2] * (len(paths) - 1) >= threshold:
            worth.append((sig, paths, biggest))
    freed = store.freed_by_groups(conn, [[ids[p] for p in paths] for _, paths, _ in worth])

    groups: list[Group] = []
    hardlinked = 0
    for g, (sig, paths, (files, size, alloc)) in enumerate(worth):
        if freed[g] < threshold:
            hardlinked += 1
            continue
        groups.append(Group(paths, files, size, alloc, freed[g], sorted(covered[sig])))

    groups.sort(key=lambda g: (-g.freed, g.paths[0]))
    total = len(groups)
    if limit is not None:
        groups = groups[:limit]
    return Report(
        inputs=inputs,
        with_names=get_meta(conn, "dirsig_names") == "1",
        min_size=min_size,
        groups=groups,
        total_groups=total,
        hardlinked_groups=hardlinked,
    )


def write_text(report: Report, out=None) -> None:
    out = out or sys.stdout
    if len(report.inputs) == 1:
        inp = report.inputs[0]
        print(f"dup report for {show_path(inp.path)} ({inp.describe()})", file=out)
    else:
        print(f"dup report for {len(report.inputs)} inputs:", file=out)
        width = max(len(show_path(i.path)) for i in report.inputs)
        for inp in report.inputs:
            print(f"  {show_path(inp.path):<{width}}  ({inp.describe()})", file=out)
    print(
        "Duplicate directory trees, largest first. 'Frees' is the space released by deleting"
        " every copy except the one marked keep (the shortest path; any copy would do).",
        file=out,
    )
    if not report.with_names:
        print("File and folder names were ignored: renamed copies count as duplicates.", file=out)
    print(file=out)
    if not report.groups:
        print(f"No duplicate trees that free at least {fmt_bytes(report.min_size)}.", file=out)
    width = len(str(len(report.groups)))
    for rank, g in enumerate(report.groups, 1):
        print(
            f"{rank:>{width}}. frees {fmt_bytes(g.freed)} · {len(g.paths)} copies"
            f" · {fmt_bytes(g.bytes)} each ({fmt_bytes(g.alloc)} on disk) · {g.files:,} files",
            file=out,
        )
        for i, p in enumerate(g.paths):
            mark = "keep" if i == 0 else "    "
            print(f"{'':>{width}}  {mark}  {show_path(p)}", file=out)
        if g.covered:
            print(
                f"{'':>{width}}        (+{len(g.covered)} more inside copies listed elsewhere)",
                file=out,
            )
    if report.groups:
        total = sum(g.freed for g in report.groups)
        shown = (
            f"top {len(report.groups)} of {report.total_groups}"
            if (len(report.groups) < report.total_groups)
            else str(len(report.groups))
        )
        print(f"\n{shown} groups, {fmt_bytes(total)} freed in total.", file=out)
    if report.hardlinked_groups:
        print(
            f"{report.hardlinked_groups} more groups share their storage through hardlinks"
            " and aren't listed.",
            file=out,
        )


def write_json(report: Report, out=None) -> None:
    out = out or sys.stdout
    data = asdict(report)
    for inp in data["inputs"]:
        inp["path"] = show_path(inp["path"])
    for rank, g in enumerate(data["groups"], 1):
        g["rank"] = rank
        g["copies"] = len(g["paths"])
        g["paths"] = [show_path(p) for p in g["paths"]]
        g["covered"] = [show_path(p) for p in g["covered"]]
    json.dump(data, out, indent=2)
    out.write("\n")


def write_csv(report: Report, out=None) -> None:
    out = out or sys.stdout
    w = csv.writer(out)
    w.writerow(["rank", "copies", "files", "bytes", "alloc", "freed", "path"])
    for rank, g in enumerate(report.groups, 1):
        for p in g.paths:
            w.writerow([rank, len(g.paths), g.files, g.bytes, g.alloc, g.freed, show_path(p)])
