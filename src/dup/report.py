"""`report`: the folders that can be deleted, and where their content stays.

A row per folder to delete, biggest first, in two tables: folders identical to another, and
folders contained in a bigger one. `sets.py` decides which folders those are. The older view,
non-overlapping groups of folders with equal signatures, is still computed for the JSON output.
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
from dup.sets import Almost, Collection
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
    almost: list[Almost] = field(default_factory=list)
    total_almost: int = 0  # before --limit
    almost_extra: int = 0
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
    found, unfreeing, small, small_bytes, almost = sets.build(
        conn, dict(members), threshold, progress
    )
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
        almost=almost[:limit] if limit is not None else almost,
        total_almost=len(almost),
        almost_extra=sum(n.extra for n in almost),
        unhashed=store.remaining(conn, all_files=True),
    )


def _count(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


UNHASHED = (
    "{n:,} files that share their size with another aren't hashed, so a contained folder can"
    " be missed: `dup hash --all` reads them."
)
IDENTICAL = ("Identical folders", "Size")
CONTAINED = ("Folders", "Size", "Contained in")
ALMOST = ("Folders", "Size", "Almost contained in", "Except")


def _collections(rows: list[Row]) -> list[tuple[bytes, list[Row]]]:
    """Rows grouped by the folder that stays, the collection that frees the most first."""
    kept: dict[bytes, list[Row]] = defaultdict(list)
    for r in rows:
        kept[r.also_in].append(r)
    return sorted(kept.items(), key=lambda c: (-sum(r.alloc for r in c[1]), c[0]))


def _identical(report: Report) -> list[tuple[list[bytes], int]]:
    """Each set of identical folders, the one that would stay first, with the size of one."""
    sets = _collections([r for r in report.rows if not r.lacks])
    return [([kept, *(r.path for r in rows)], rows[0].alloc) for kept, rows in sets]


def _contained(report: Report) -> list[tuple[bytes, list[Row]]]:
    return _collections([r for r in report.rows if r.lacks])


def _labels(report: Report):
    roots = [i.path for i in report.inputs]
    names = short_names(roots)
    return lambda path: _label(path, roots, names)


def _summary(report: Report) -> str:
    limit = fmt_bytes(max(report.min_size, 1))
    total = _count(report.total_rows, "folder")
    parts = [
        f"top {len(report.rows):,} of {total}" if len(report.rows) < report.total_rows else total
    ]
    if report.small_rows:
        size = fmt_bytes(report.small_bytes)
        parts.append(f"{report.small_rows:,} more under {limit} ({size}) not listed")
    if report.small_collections:
        groups = _count(report.small_collections, "group")
        parts.append(f"{groups} of hardlinked copies not listed")
    return " · ".join(parts)


def _except(n: Almost) -> list[str]:
    lines = [f"{_count(n.strays, 'file')} ({fmt_bytes(n.stray_bytes)}):"]
    lines += [show_path(os.path.relpath(path, n.path)) for path, _ in n.names]
    if n.strays > len(n.names):
        lines.append(f"and {n.strays - len(n.names):,} more")
    return lines


def _almost_summary(report: Report) -> str:
    shown = (
        f"top {len(report.almost):,} of {report.total_almost:,} more folders"
        if len(report.almost) < report.total_almost
        else _count(report.total_almost, "more folder")
    )
    return (
        f"{shown} can go except the files named, which have no copy in the other folder; that"
        f" frees about {fmt_bytes(report.almost_extra)} more."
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
    width = shutil.get_terminal_size(fallback=(200, 24)).columns
    print(f"{fmt_bytes(report.total_freed)} could be freed\n{_summary(report)}", file=out)
    if report.unhashed:
        print(textwrap.fill(UNHASHED.format(n=report.unhashed), width), file=out)
    print(file=out)
    if report.rows:
        label = _labels(report)
        sets = _identical(report)
        if sets:
            table = [("\n".join(label(p) for p in paths), fmt_bytes(size)) for paths, size in sets]
            grid = tabulate(
                table,
                headers=IDENTICAL,
                tablefmt="simple_grid",
                colalign=("left", "right"),
                maxcolwidths=[max(30, width - 20), None],
            )
            print(f"{grid}\n", file=out)
        path = max(30, (width - 22) // 2)
        table = []
        for kept, rows in _contained(report):
            names: list[str] = []
            sizes: list[str] = []
            for r in rows:
                lines = textwrap.wrap(label(r.path), path, break_on_hyphens=False) or [""]
                names += lines
                sizes += [fmt_bytes(r.alloc)] + [""] * (len(lines) - 1)
            table.append(("\n".join(names), "\n".join(sizes), label(kept)))
        if table:
            grid = tabulate(
                table,
                headers=CONTAINED,
                tablefmt="simple_grid",
                colalign=("left", "right", "left"),
                maxcolwidths=[path, None, path],
            )
            print(f"{grid}\n", file=out)
    if report.almost:
        label = _labels(report)
        table = [
            (label(n.path), fmt_bytes(n.alloc), label(n.inside), "\n".join(_except(n)))
            for n in report.almost
        ]
        path = max(30, (width - 22 - 50) // 2)
        grid = tabulate(
            table,
            headers=ALMOST,
            tablefmt="simple_grid",
            colalign=("left", "right", "left", "left"),
            maxcolwidths=[path, None, path, 48],
        )
        print(f"{_almost_summary(report)}\n\n{grid}", file=out)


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
    for n in data["almost"]:
        n["path"], n["inside"] = show_path(n["path"]), show_path(n["inside"])
        n["names"] = [{"path": show_path(path), "size": size} for path, size in n["names"]]
    json.dump(data, out, indent=2)
    out.write("\n")


def write_csv(report: Report, out=None) -> None:
    out = out or sys.stdout
    w = csv.writer(out)
    w.writerow(["alloc", "folder", "also_in", "relation", "files", "other_files", "except"])
    for r in report.rows:
        relation = "contained" if r.lacks else "identical"
        row = [r.alloc, show_path(r.path), show_path(r.also_in), relation, r.files, r.other_files]
        w.writerow([*row, 0])
    for n in report.almost:
        w.writerow(
            [n.alloc, show_path(n.path), show_path(n.inside), "almost", n.files, "", n.strays]
        )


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
    if report.unhashed:
        body.append(f'<p class="note">{esc(UNHASHED.format(n=report.unhashed))}</p>')
    section = len(body)
    label = _labels(report)
    sets = _identical(report)
    if sets:
        body.append(
            f'<div class="scroll"><table class="pairs"><thead><tr><th>{esc(IDENTICAL[0])}</th>'
            f'<th class="num">{esc(IDENTICAL[1])}</th></tr></thead><tbody>'
        )
        for paths, size in sets:
            names = "".join(f'<div class="path">{esc(label(p))}</div>' for p in paths)
            body.append(f'<tr><td>{names}</td><td class="num">{esc(fmt_bytes(size))}</td></tr>')
        body.append("</tbody></table></div>")
    held = _contained(report)
    if held:
        body.append(
            f'<div class="scroll"><table class="pairs"><thead><tr><th>{esc(CONTAINED[0])}</th>'
            f'<th class="num">Size</th><th>{esc(CONTAINED[2])}</th></tr></thead><tbody>'
        )
        for kept, rows in held:
            for n, r in enumerate(rows):
                stays = f'<td class="path" rowspan="{len(rows)}">{esc(label(kept))}</td>'
                body.append(
                    f"<tr{' class="more"' if n else ''}>"
                    f'<td class="path">{esc(label(r.path))}</td>'
                    f'<td class="num">{esc(fmt_bytes(r.alloc))}</td>{"" if n else stays}</tr>'
                )
        body.append("</tbody></table></div>")
    if report.almost:
        head = "".join(
            f"<th{' class="num"' if title == 'Size' else ''}>{esc(title)}</th>" for title in ALMOST
        )
        body.append(
            f'<p class="note">{esc(_almost_summary(report))}</p>'
            f'<div class="scroll"><table class="pairs almost"><thead><tr>{head}</tr></thead><tbody>'
        )
        for n in report.almost:
            first, *names = _except(n)
            listed = "".join(f'<div class="path">{esc(name)}</div>' for name in names)
            body.append(
                f'<tr><td class="path">{esc(label(n.path))}</td>'
                f'<td class="num">{esc(fmt_bytes(n.alloc))}</td>'
                f'<td class="path">{esc(label(n.inside))}</td>'
                f"<td>{esc(first)}{listed}</td></tr>"
            )
        body.append("</tbody></table></div>")
    if len(body) > section:
        body.insert(section, "<section>")
        body.append("</section>")
    template = resources.files("dup").joinpath("report.html").read_text(encoding="utf-8")
    title = f"dup: {fmt_bytes(report.total_freed)} in duplicate folders"
    return template.replace("__TITLE__", esc(title), 1).replace("__BODY__", "\n".join(body), 1)
