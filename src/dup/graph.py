"""A self-contained HTML map of where the duplicates are.

Areas are the folders at a chosen depth below each input (at depth 1, its top-level
folders). With several inputs, labels start with a short name for the input: the shortest end
of its path that tells it apart from the others (data, hdd1, ...).

A link between two areas carries the bytes of every duplicate group that has copies in both.
All counting happens here; the page only lays out and draws. Views are precomputed for every
depth and area limit the page offers, so the page needs no aggregation logic of its own.
"""

import json
import os
from collections import Counter
from importlib import resources
from itertools import combinations
from pathlib import Path

from dup import report, store
from dup.util import show_path

DEPTHS = (1, 2, 3)
AREA_LIMITS = (8, 12, 20, 30)


def area_of(path: bytes, roots: list[bytes], depth: int) -> bytes:
    """The ancestor of `path` at `depth` below its scan root, or `path` itself if shallower."""
    for root in roots:
        if path == root:
            return root
        prefix = root.rstrip(b"/") + b"/"
        if path.startswith(prefix):
            parts = path[len(prefix) :].split(b"/")
            return path if len(parts) <= depth else prefix + b"/".join(parts[:depth])
    return path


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


def label_of(path: bytes, roots: list[bytes], names: dict[bytes, bytes] | None = None) -> str:
    """A path relative to its input, led by the input's short name when there are several."""
    names = names if names is not None else short_names(roots)
    for root in roots:
        if path == root:
            return show_path(names[root])
        prefix = root.rstrip(b"/") + b"/"
        if path.startswith(prefix):
            rel = path[len(prefix) :]
            return show_path(names[root] + b"/" + rel if len(roots) > 1 else rel)
    return show_path(path)


def _outermost(paths: list[tuple[bytes, int]]) -> int:
    """Total alloc of the given (path, alloc) pairs, skipping paths nested inside another."""
    total = 0
    last: bytes | None = None
    for path, alloc in sorted(paths):
        if last is not None and path.startswith(last + b"/"):
            continue
        total += alloc
        last = path
    return total


def _outermost_units(paths: set[bytes]) -> set[bytes]:
    return {p for p in paths if not any(_inside(p, q) for q in paths if q != p)}


def _inside(path: bytes, outer: bytes) -> bool:
    return path.startswith(outer.rstrip(b"/") + b"/")


def build_view(
    depth: int,
    limit: int,
    groups: list[report.Group],
    roots: list[bytes],
    dir_stats: dict[bytes, tuple[int, int, int]],
) -> dict:
    """Nodes (areas, in path order, "Other" last) and links between them for one view.

    Areas are the folders at `depth`. A duplicated folder above that depth is one area of its
    own, and the folders below it aren't areas, so no data is drawn twice.
    """
    shallow = _outermost_units(
        {p for g in groups for p in g.paths if dir_stats.get(p, (depth,))[0] < depth}
    )

    def area(path: bytes) -> bytes:
        unit = path
        while True:
            if unit in shallow:
                return unit
            parent = os.path.dirname(unit)
            if parent == unit:
                return area_of(path, roots, depth)
            unit = parent

    group_areas = [Counter(area(p) for p in g.paths) for g in groups]
    sizes: dict[bytes, tuple[int, int]] = {
        p: (files, alloc)
        for p, (d, files, alloc) in dir_stats.items()
        if d == depth and not any(_inside(p, u) for u in shallow)
    }
    members: dict[bytes, list[tuple[bytes, int]]] = {}
    for g in groups:
        for p in g.paths:
            a = area(p)
            sizes.setdefault(a, dir_stats.get(a, (0, 0, 0))[1:])
            members.setdefault(a, []).append((p, g.alloc))
    dup = {a: _outermost(m) for a, m in members.items()}

    ranked = sorted(
        (a for a in sizes if sizes[a][1] > 0 or dup.get(a, 0) > 0),
        key=lambda a: (-dup.get(a, 0), -sizes[a][1], a),
    )
    shown, rest = (
        (ranked[: limit - 1], ranked[limit - 1 :]) if len(ranked) > limit else (ranked, [])
    )
    shown.sort()
    names = short_names(roots)
    index = {a: i for i, a in enumerate(shown)}
    other = len(shown) if rest else -1

    nodes = [
        {
            "id": show_path(a),
            "label": label_of(a, roots, names),
            "files": sizes[a][0],
            "size": sizes[a][1],
            "dup": dup.get(a, 0),
            "internal": 0,
            "groups": [],
            "other": False,
            "count": 1,
        }
        for a in shown
    ]
    if rest:
        nodes.append(
            {
                "id": None,
                "label": f"Other ({len(rest)} areas)",
                "files": sum(sizes[a][0] for a in rest),
                "size": sum(sizes[a][1] for a in rest),
                "dup": sum(dup.get(a, 0) for a in rest),
                "internal": 0,
                "groups": [],
                "other": True,
                "count": len(rest),
            }
        )

    links: dict[tuple[int, int], dict] = {}
    for gi, (g, counts) in enumerate(zip(groups, group_areas, strict=True)):
        per_node: Counter[int] = Counter()
        for a, c in counts.items():
            per_node[index.get(a, other)] += c
        for n, c in per_node.items():
            nodes[n]["internal"] += (c - 1) * g.alloc
            nodes[n]["groups"].append(gi)
        for a, b in combinations(sorted(per_node), 2):
            link = links.setdefault((a, b), {"a": a, "b": b, "bytes": 0, "groups": []})
            link["bytes"] += g.alloc
            link["groups"].append(gi)
    return {"nodes": nodes, "links": sorted(links.values(), key=lambda link: -link["bytes"])}


def build_data(conn, *, min_size: int, max_groups: int) -> dict:
    rep = report.build(conn, min_size=min_size)
    groups = rep.groups[:max_groups]
    roots = store.input_roots(conn)
    dir_stats = {
        p: (depth, files, alloc)
        for p, depth, files, alloc in store.dirs_up_to_depth(conn, max(DEPTHS))
    }
    names = short_names(roots)
    return {
        "inputs": [
            {
                "path": show_path(i.path),
                "name": show_path(names.get(i.path, i.path)),
                "scanned_at": i.scanned_at,
            }
            for i in rep.inputs
        ],
        "with_names": rep.with_names,
        "min_size": min_size,
        "total_groups": rep.total_groups,
        "total_freed": sum(g.freed for g in rep.groups),
        "hardlinked_groups": rep.hardlinked_groups,
        "groups": [
            {
                "paths": [show_path(p) for p in g.paths],
                "labels": [label_of(p, roots, names) for p in g.paths],
                "freed": g.freed,
                "alloc": g.alloc,
                "bytes": g.bytes,
                "files": g.files,
                "covered": len(g.covered),
            }
            for g in groups
        ],
        "depths": list(DEPTHS),
        "limits": list(AREA_LIMITS),
        "views": {
            f"{d}:{n}": build_view(d, n, groups, roots, dir_stats)
            for d in DEPTHS
            for n in AREA_LIMITS
        },
    }


def render_html(data: dict) -> str:
    template = resources.files("dup").joinpath("graph.html").read_text(encoding="utf-8")
    # "<" never appears raw inside the script element, so no path can close it early.
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return template.replace("__DUP_DATA__", payload, 1)


def write_html(data: dict, path: str | os.PathLike) -> None:
    Path(path).write_text(render_html(data), encoding="utf-8")
