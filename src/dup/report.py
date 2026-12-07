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

The HTML format adds where the duplicates are: each top folder of each input with how much of
its data has a copy. It is a static page with no script.
"""

import csv
import html
import json
import os
import shutil
import sys
import textwrap
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from importlib import resources

from tabulate import tabulate

from dup import sets, store
from dup.sets import Collection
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
class Row:
    """One folder that can be deleted: all of it is also in `also_in`."""

    path: bytes
    also_in: bytes
    alloc: int
    files: int
    other_files: int
    lacks: int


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
    collections: list[Collection] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    total_rows: int = 0  # before --limit
    total_freed: int = 0
    small_collections: int = 0
    small_rows: int = 0
    small_bytes: int = 0
    unhashed: int = 0


def _inside_any(path: bytes, dirs: set[bytes]) -> bool:
    parent = os.path.dirname(path)
    while parent != path:
        if parent in dirs:
            return True
        path, parent = parent, os.path.dirname(parent)
    return False


def build(conn, *, min_size: int, limit: int | None = None, progress: float = 0.0) -> Report:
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
    found, unfreeing, small, small_bytes = sets.build(conn, dict(members), threshold, progress)
    rows = sorted(
        (
            Row(m.path, c.path, m.alloc, m.files, c.files, m.lacks)
            for c in found
            for m in c.equals + c.subsets
        ),
        key=lambda r: (-r.alloc, r.path),
    )
    return Report(
        inputs=inputs,
        with_names=get_meta(conn, "dirsig_names") == "1",
        min_size=min_size,
        groups=groups[:limit] if limit is not None else groups,
        total_groups=len(groups),
        hardlinked_groups=hardlinked,
        collections=found,
        rows=rows[:limit] if limit is not None else rows,
        total_rows=len(rows),
        total_freed=sum(c.freed for c in found),
        small_collections=unfreeing,
        small_rows=small,
        small_bytes=small_bytes,
        unhashed=store.remaining(conn, all_files=True),
    )


def _count(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


UNHASHED = (
    "{n:,} files that share their size with another aren't hashed, so a contained folder can"
    " be missed: `dup hash --all` reads them."
)
TABLES = ("Identical to", "Contained in")


def _tables(report: Report) -> list[tuple[str, list[Row]]]:
    split = ([r for r in report.rows if not r.lacks], [r for r in report.rows if r.lacks])
    return [(title, rows) for title, rows in zip(TABLES, split, strict=True) if rows]


def _labels(report: Report):
    roots = [i.path for i in report.inputs]
    names = short_names(roots)
    return lambda path: _label(path, roots, names)


def _summary(report: Report) -> str:
    shown = (
        f"top {len(report.rows):,} of {report.total_rows:,}"
        if len(report.rows) < report.total_rows
        else f"{len(report.rows):,}"
    )
    return f"{shown} folders; deleting all of them frees {fmt_bytes(report.total_freed)}."


def _unlisted(report: Report) -> list[str]:
    limit = fmt_bytes(max(report.min_size, 1))
    lines = []
    if report.small_rows:
        lines.append(
            f"{_count(report.small_rows, 'more folder')} could go but"
            f" {'is' if report.small_rows == 1 else 'are'} under {limit} each"
            f" ({fmt_bytes(report.small_bytes)} in all) and"
            f" {'is' if report.small_rows == 1 else 'are'}n't listed."
        )
    if report.small_collections:
        lines.append(
            f"{_count(report.small_collections, 'more group')} of hardlinked copies would free"
            f" less than {limit} and {'is' if report.small_collections == 1 else 'are'}n't listed."
        )
    return lines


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
    width = shutil.get_terminal_size(fallback=(200, 24)).columns
    if report.unhashed:
        print(textwrap.fill(UNHASHED.format(n=report.unhashed), width), file=out)
    print(file=out)
    if not report.rows:
        print(f"No folders whose removal frees at least {fmt_bytes(report.min_size)}.", file=out)
    else:
        label = _labels(report)
        path = max(30, (width - 22) // 2)
        for title, rows in _tables(report):
            grid = tabulate(
                [(label(r.path), fmt_bytes(r.alloc), label(r.also_in)) for r in rows],
                headers=("Delete", "Size", title),
                tablefmt="simple_grid",
                colalign=("left", "right", "left"),
                maxcolwidths=[path, None, path],
            )
            print(f"{grid}\n", file=out)
        print(_summary(report), file=out)
    for line in _unlisted(report):
        print(line, file=out)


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
    for c in data["collections"]:
        c["path"] = show_path(c["path"])
        for m in c["equals"] + c["subsets"]:
            m["path"] = show_path(m["path"])
    for r in data["rows"]:
        r["path"], r["also_in"] = show_path(r["path"]), show_path(r["also_in"])
        r["identical"] = not r["lacks"]
    json.dump(data, out, indent=2)
    out.write("\n")


def write_csv(report: Report, out=None) -> None:
    out = out or sys.stdout
    w = csv.writer(out)
    w.writerow(["alloc", "delete", "also_in", "relation", "files", "other_files"])
    for r in report.rows:
        relation = "contained" if r.lacks else "identical"
        row = [r.alloc, show_path(r.path), show_path(r.also_in), relation, r.files, r.other_files]
        w.writerow(row)


# ---- the HTML page ----------------------------------------------------------------------


def short_names(roots: list[bytes]) -> dict[bytes, bytes]:
    """The shortest trailing part of each path that is unique among them."""
    parts = {r: [p for p in r.split(b"/") if p] or [b"/"] for r in roots}
    used = dict.fromkeys(roots, 1)
    while True:
        names = {r: b"/".join(parts[r][-used[r] :]) for r in roots}
        counts = Counter(names.values())
        clashing = [r for r in roots if counts[names[r]] > 1 and used[r] < len(parts[r])]
        if not clashing:
            return names
        for r in clashing:
            used[r] += 1


def _label(path: bytes, roots: list[bytes], names: dict[bytes, bytes]) -> str:
    """A path relative to its input, led by the input's short name when there are several."""
    for root in roots:
        if path == root:
            return show_path(names[root])
        prefix = root.rstrip(b"/") + b"/"
        if path.startswith(prefix):
            rel = path[len(prefix) :]
            return show_path(names[root] + b"/" + rel if len(roots) > 1 else rel)
    return show_path(path)


def render_html(report: Report) -> str:
    esc = html.escape
    first = report.inputs[0]
    where = (
        f"{esc(show_path(first.path))} · {esc(first.describe().replace('T', ' '))}"
        if len(report.inputs) == 1
        else " · ".join(esc(show_path(i.path)) for i in report.inputs)
    )
    body = [
        "<h1>Duplicate folders</h1>",
        f'<p class="meta">{where}</p>',
        f'<p class="big">{esc(fmt_bytes(report.total_freed))} could be freed</p>',
        f'<p class="note">{esc(_summary(report))}</p>',
    ]
    body += [f'<p class="note">{esc(line)}</p>' for line in _unlisted(report)]
    if report.unhashed:
        body.append(f'<p class="note">{esc(UNHASHED.format(n=report.unhashed))}</p>')
    body.append("<section><h2>What can be deleted</h2>")
    label = _labels(report)
    for title, rows in _tables(report):
        body.append(
            '<div class="scroll"><table class="pairs"><thead><tr><th>Delete</th>'
            f'<th class="num">Size</th><th>{esc(title)}</th></tr></thead><tbody>'
        )
        for r in rows:
            body.append(
                f'<tr><td class="path">{esc(label(r.path))}</td>'
                f'<td class="num">{esc(fmt_bytes(r.alloc))}</td>'
                f'<td class="path">{esc(label(r.also_in))}</td></tr>'
            )
        body.append("</tbody></table></div>")
    if not report.rows:
        body.append(
            f"<p>No folders whose removal frees at least {esc(fmt_bytes(report.min_size))}.</p>"
        )
    body.append("</section>")
    template = resources.files("dup").joinpath("report.html").read_text(encoding="utf-8")
    title = f"dup: {fmt_bytes(report.total_freed)} in duplicate folders"
    return template.replace("__TITLE__", esc(title), 1).replace("__BODY__", "\n".join(body), 1)
