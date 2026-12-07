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
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from importlib import resources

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
    total_collections: int = 0
    total_freed: int = 0
    small_collections: int = 0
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
    found, small = sets.build(conn, dict(members), threshold, progress)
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
        collections=found[:limit] if limit is not None else found,
        total_collections=len(found),
        total_freed=sum(c.freed for c in found),
        small_collections=small,
        unhashed=store.remaining(conn, all_files=True),
    )


def _count(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _sentence(c: Collection) -> str:
    said = [
        f"equal to {_count(len(c.equals), 'folder')}" if c.equals else "",
        f"a superset of {_count(len(c.subsets), 'folder')}" if c.subsets else "",
    ]
    many = len(c.equals) + len(c.subsets) > 1
    return (
        f"is {' and '.join(x for x in said if x)}."
        f" Deleting {'them' if many else 'it'} frees {fmt_bytes(c.freed)}."
    )


LEGEND = (
    "Each numbered folder holds every file of the folders listed under it, counting every"
    " copy. An equal folder holds exactly the same files; a subset holds fewer, and 'lacks'"
    " says how many. Names and layout are ignored; empty files, symlinks and special files"
    " aren't counted. 'Frees' is the space released by deleting the listed folders and keeping"
    " the numbered one."
)
UNHASHED = (
    "{n:,} files that share their size with another aren't hashed, so a subset can be missed:"
    " `dup hash --all` reads them."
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
    print(LEGEND, file=out)
    if report.unhashed:
        print(UNHASHED.format(n=report.unhashed), file=out)
    if not report.collections:
        print(f"\nNo folders whose removal frees at least {fmt_bytes(report.min_size)}.", file=out)
    for rank, c in enumerate(report.collections, 1):
        print(
            f"\n{rank}. {show_path(c.path)} ({fmt_bytes(c.alloc)}, {_count(c.files, 'file')})"
            f"\n   {_sentence(c)}",
            file=out,
        )
        for title, listed in (("Equal", c.equals), ("Subsets", c.subsets)):
            if listed:
                print(f"   {title}:", file=out)
            for m in listed:
                lacks = f"  lacks {m.lacks:,}" if m.lacks else ""
                print(
                    f"     {fmt_bytes(m.alloc):>10}  {m.files:>11,} files{lacks}"
                    f"  {show_path(m.path)}",
                    file=out,
                )
    if report.collections:
        shown = (
            f"top {len(report.collections):,} of {report.total_collections:,}"
            if len(report.collections) < report.total_collections
            else f"{len(report.collections):,}"
        )
        print(
            f"\n{shown} folders to keep; deleting what they cover frees"
            f" {fmt_bytes(report.total_freed)} in total.",
            file=out,
        )
    if report.small_collections:
        print(
            f"{report.small_collections:,} more would free less than"
            f" {fmt_bytes(max(report.min_size, 1))} each (hardlinked copies free nothing) and"
            " aren't listed.",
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
    for rank, c in enumerate(data["collections"], 1):
        c["rank"] = rank
        c["path"] = show_path(c["path"])
        for m in c["equals"] + c["subsets"]:
            m["path"] = show_path(m["path"])
    json.dump(data, out, indent=2)
    out.write("\n")


def write_csv(report: Report, out=None) -> None:
    out = out or sys.stdout
    w = csv.writer(out)
    w.writerow(["rank", "relation", "files", "alloc", "lacks", "freed", "path"])
    for rank, c in enumerate(report.collections, 1):
        w.writerow([rank, "keep", c.files, c.alloc, 0, c.freed, show_path(c.path)])
        for relation, listed in (("equal", c.equals), ("subset", c.subsets)):
            for m in listed:
                w.writerow([rank, relation, m.files, m.alloc, m.lacks, "", show_path(m.path)])


# ---- the HTML page ----------------------------------------------------------------------


@dataclass
class Area:
    label: str
    depth: int
    alloc: int
    copied: int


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


def _copied(area: bytes, alloc: int, members: list[tuple[bytes, int, bool]]) -> int:
    """How much of an area is in a listed folder. `members` are (folder, counted size, whether
    that is all of it), shortest path first, so a folder inside another is counted once."""
    counted: set[bytes] = set()
    total = 0
    for path, size, whole in members:
        if path == area:
            return min(size, alloc)
        if whole and _inside_any(area, {path}):
            return alloc
        if _inside_any(path, {area}) and not _inside_any(path, counted):
            counted.add(path)
            total += size
    return min(total, alloc)


def _members(report: Report) -> list[tuple[bytes, int, bool]]:
    found = []
    for c in report.collections:
        listed = c.equals + c.subsets
        found += [(m.path, m.alloc, True) for m in listed]
        if c.equals:
            found.append((c.path, c.alloc, True))
        else:
            found.append((c.path, min(c.alloc, max(m.alloc for m in listed)), False))
    return sorted(found, key=lambda m: (len(m[0]), m[0]))


def areas(conn, report: Report) -> list[Area]:
    """Where the listed folders are: every top folder, each followed by its sub-folders that
    hold some, biggest first (none under a top folder that is listed as a whole)."""
    roots = store.input_roots(conn)
    names = short_names(roots)
    members = _members(report)
    whole = {p for p, _, all_of_it in members if all_of_it}
    rows: dict[bytes, tuple[int, int, int]] = {}
    for path, depth, _, alloc in store.dirs_up_to_depth(conn, 2):
        if depth:
            rows[path] = (depth, alloc, _copied(path, alloc, members))
    tops = sorted(
        (p for p, (depth, _, _) in rows.items() if depth == 1),
        key=lambda p: (-rows[p][2], -rows[p][1], p),
    )
    listed: list[Area] = []
    for top in tops:
        listed.append(Area(_label(top, roots, names), 1, rows[top][1], rows[top][2]))
        if top in whole or _inside_any(top, whole):
            continue
        inside = [
            p for p, (depth, _, copied) in rows.items()
            if depth == 2 and copied and os.path.dirname(p) == top
        ]  # fmt: skip
        for p in sorted(inside, key=lambda p: (-rows[p][2], p)):
            listed.append(Area(_label(p, roots, names), 2, rows[p][1], rows[p][2]))
    return listed


def _table(title: str, listed, lacks: bool) -> str:
    esc = html.escape
    head = '<th>Folder</th><th class="num">Size</th><th class="num">Files</th>'
    if lacks:
        head += '<th class="num">Lacks</th>'
    rows = "".join(
        f'<tr><td class="path">{esc(show_path(m.path))}</td>'
        f'<td class="num">{esc(fmt_bytes(m.alloc))}</td><td class="num">{m.files:,}</td>'
        + (f'<td class="num">{m.lacks:,}</td>' if lacks else "")
        + "</tr>"
        for m in listed
    )
    return (
        f'<div class="scroll"><table><caption>{title}</caption><thead><tr>{head}</tr></thead>'
        f"<tbody>{rows}</tbody></table></div>"
    )


def render_html(report: Report, listed: list[Area]) -> str:
    esc = html.escape
    first = report.inputs[0]
    where = (
        f"{esc(show_path(first.path))} · {esc(first.describe().replace('T', ' '))}"
        if len(report.inputs) == 1
        else " · ".join(esc(show_path(i.path)) for i in report.inputs)
    )
    shown = (
        f"the top {len(report.collections):,} of {report.total_collections:,}"
        if len(report.collections) < report.total_collections
        else f"{len(report.collections):,}"
    )
    body = [
        "<h1>Duplicate folders</h1>",
        f'<p class="meta">{where}</p>',
        f'<p class="big">{esc(fmt_bytes(report.total_freed))} could be freed</p>',
        f'<p class="note">by deleting the folders that {shown} kept folders cover, each'
        f" freeing at least {esc(fmt_bytes(report.min_size))}.</p>",
    ]
    if report.small_collections:
        body.append(
            f'<p class="note">{report.small_collections:,} more would free less (hardlinked'
            " copies free nothing) and aren't listed.</p>"
        )
    if report.unhashed:
        body.append(f'<p class="note">{esc(UNHASHED.format(n=report.unhashed))}</p>')
    if listed:
        body.append(
            "<section><h2>Where they are</h2>"
            '<p class="note">Each top folder, and under it the folders that hold some of the'
            ' folders listed below. "Has a copy" counts all of a folder that is equal to'
            " another or a subset of one, and of a superset as much as its largest subset.</p>"
            '<div class="scroll"><table><thead><tr><th>Folder</th><th class="num">Size</th>'
            '<th class="num">Has a copy</th><th>Share of the folder</th></tr></thead><tbody>'
        )
        for a in listed:
            share = 100 * a.copied / a.alloc if a.alloc else 0.0
            body.append(
                f'<tr class="{"top" if a.depth == 1 else "sub"}"><td>{esc(a.label)}</td>'
                f'<td class="num">{esc(fmt_bytes(a.alloc))}</td>'
                f'<td class="num">{esc(fmt_bytes(a.copied)) if a.copied else "–"}</td>'
                f'<td class="share"><span class="bar"><i style="width:{share:.1f}%"></i></span>'
                f"{share:.0f}%</td></tr>"
            )
        body.append("</tbody></table></div></section>")
    body.append(
        f'<section><h2>Folders to keep, and what they cover</h2><p class="note">{esc(LEGEND)}</p>'
    )
    if not report.collections:
        body.append(
            f"<p>No folders whose removal frees at least {esc(fmt_bytes(report.min_size))}.</p>"
        )
    for rank, c in enumerate(report.collections, 1):
        body.append(
            f'<div class="set"><h3><span class="rank">{rank}</span>{esc(show_path(c.path))}</h3>'
            f"<p>{esc(fmt_bytes(c.alloc))} · {esc(_count(c.files, 'file'))} ·"
            f" {esc(_sentence(c))}</p>"
        )
        if c.equals:
            body.append(_table("Equal", c.equals, False))
        if c.subsets:
            body.append(_table("Subsets", c.subsets, True))
        body.append("</div>")
    body.append("</section>")
    template = resources.files("dup").joinpath("report.html").read_text(encoding="utf-8")
    title = f"dup: {fmt_bytes(report.total_freed)} in duplicate folders"
    return template.replace("__TITLE__", esc(title), 1).replace("__BODY__", "\n".join(body), 1)
