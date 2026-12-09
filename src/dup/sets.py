"""Folders as collections: one folder to keep, the folders equal to it and its subsets.

A folder's content is its non-empty files, each path counting once. A is a subset of B when B
has at least as many files of every content as A has, and equal when that holds both ways.
Names and layout don't matter; symlinks and special files aren't content.

Folders with the same signature are equal already. Subsets are proposed by `similar.contained`
from samples and then decided by counting every file (`store.set_relations`). Each folder to
delete is given to one folder to keep, such that no folder to delete is inside, around or the
same as a folder to keep: deleting everything listed leaves every kept folder as it is.

A folder that a few files keep from being a subset is "almost" one: everything in it but those
files can go. It is chosen under the same rule, after the others.
"""

import logging
import os
from collections import defaultdict
from dataclasses import dataclass, field

from dup import store

logger = logging.getLogger(__name__)


@dataclass
class Member:
    path: bytes
    files: int
    alloc: int
    lacks: int = 0  # files of the kept folder that have no counterpart in this one


@dataclass
class Collection:
    path: bytes
    files: int
    alloc: int
    equals: list[Member] = field(default_factory=list)
    subsets: list[Member] = field(default_factory=list)
    freed: int = 0


@dataclass
class Almost:
    path: bytes
    files: int
    alloc: int
    inside: bytes
    strays: int
    stray_bytes: int
    extra: int = 0  # allocated bytes not already in a folder listed for deletion
    names: list[tuple[bytes, int]] = field(default_factory=list)


ALMOST_FILES = 10
ALMOST_SHARE = 0.01
NAMED = 5


def _above(path: bytes):
    parent = os.path.dirname(path)
    while parent != path:
        yield parent
        path, parent = parent, os.path.dirname(parent)


def _inside(path: bytes, folders) -> bool:
    return any(p in folders for p in _above(path))


class _Classes:
    def __init__(self) -> None:
        self.parent: dict[bytes, bytes] = {}

    def find(self, x: bytes) -> bytes:
        root = x
        while self.parent.setdefault(root, root) != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, x: bytes, y: bytes) -> None:
        x, y = self.find(x), self.find(y)
        if x != y:
            self.parent[max(x, y)] = min(x, y)


class _Choice:
    """Which folders go and which folder keeps each, built one decision at a time."""

    def __init__(self) -> None:
        self.kept: set[bytes] = set()
        self.gone: set[bytes] = set()
        self.around_kept: set[bytes] = set()
        self.around_gone: set[bytes] = set()
        self.keeper: dict[bytes, bytes] = {}

    def lost(self, path: bytes) -> bool:
        return path in self.gone or _inside(path, self.gone)

    def can_go(self, path: bytes) -> bool:
        return not (
            path in self.kept
            or path in self.around_kept
            or _inside(path, self.kept)
            or self.lost(path)
        )

    def can_keep(self, path: bytes) -> bool:
        return not (path in self.around_gone or self.lost(path))

    def holder(self, path: bytes) -> bytes | None:
        """The folder that holds all of `path` once the folders chosen so far are gone."""
        if path in self.gone:
            return self.keeper[path]
        for parent in _above(path):
            if parent in self.gone:
                return self.keeper[parent]
        return None if path in self.around_gone else path

    def take(self, target: bytes, keeper: bytes) -> None:
        self.gone.add(target)
        self.around_gone.update(_above(target))
        self.kept.add(keeper)
        self.around_kept.update(_above(keeper))
        self.keeper[target] = keeper

    def targets(self) -> list[bytes]:
        return sorted(t for t in self.gone if not _inside(t, self.gone))


def _relations(
    same: list[tuple[bytes, bytes]], counted: dict[tuple[bytes, bytes], tuple[int, int]]
):
    """(class of each folder, members of each class, classes each class is a subset of)."""
    classes = _Classes()
    for a, b in same:
        classes.union(a, b)
    for (a, b), (a_alone, b_alone) in counted.items():
        if a_alone == 0 and b_alone == 0:
            classes.union(a, b)
    direct: dict[bytes, set[bytes]] = defaultdict(set)
    for (a, b), (a_alone, b_alone) in counted.items():
        a_class, b_class = classes.find(a), classes.find(b)
        if a_alone == 0 and b_alone > 0:
            direct[a_class].add(b_class)
        elif b_alone == 0 and a_alone > 0:
            direct[b_class].add(a_class)
    members: dict[bytes, list[bytes]] = defaultdict(list)
    for path in list(classes.parent):
        members[classes.find(path)].append(path)
    supersets: dict[bytes, set[bytes]] = {}

    def climb(c: bytes) -> set[bytes]:
        if c not in supersets:
            supersets[c] = set()
            for up in direct.get(c, ()):
                supersets[c] |= {up} | climb(up)
            supersets[c].discard(c)
        return supersets[c]

    for c in members:
        climb(c)
    return classes, members, supersets


def _choose(classes: _Classes, members, supersets, alloc: dict[bytes, int], floor: int) -> _Choice:
    """Biggest first, give each folder that can go to a folder that holds all of it. A folder
    smaller than `floor` only goes to a folder it is equal to. A bigger folder that holds one
    of its copies, and isn't kept for anything else, comes after the copies themselves: it
    would only keep that copy from going."""
    choice = _Choice()
    folders = [p for c, paths in members.items() if len(paths) > 1 or supersets[c] for p in paths]
    for t in sorted(folders, key=lambda p: (-alloc.get(p, 0), len(p), p)):
        if not choice.can_go(t):
            continue
        own = classes.find(t)
        small = alloc.get(t, 0) < floor
        copies = [m for m in members[own] if m != t]
        best = None
        for c in (own,) if small else (own, *sorted(supersets[own])):
            for m in members[c]:
                k = choice.holder(m)
                if k is None or k == t or k in _above(t) or t in _above(k):
                    continue
                equal = classes.find(k) == own
                if small and not equal:
                    continue
                rank = (
                    not equal and k not in choice.kept and any(k in _above(m) for m in copies),
                    k not in choice.kept,
                    equal != (k in choice.kept),
                    alloc.get(k, 0) if not equal else 0,
                    len(k),
                    k,
                )
                if best is None or rank < best[0]:
                    best = (rank, k, equal)
        if best is None:
            continue
        _, k, equal = best
        swap = (
            equal
            and k not in choice.kept
            and (len(t), t) < (len(k), k)
            and choice.can_go(k)
            and choice.can_keep(t)
        )
        if swap:
            choice.take(k, t)
        else:
            choice.take(t, k)
    return choice


def _ready(pending: set[tuple[bytes, bytes]], choice: _Choice) -> list[tuple[bytes, bytes]]:
    """The pairs worth counting now: their folder isn't going or staying with a folder around
    it, and no pair around them is still waiting to be counted."""
    alive = {(a, b) for a, b in pending if not choice.lost(a) and not _inside(a, choice.kept)}
    by_a: dict[bytes, list[bytes]] = defaultdict(list)
    for a, b in alive:
        by_a[a].append(b)
    return sorted(
        (a, b)
        for a, b in alive
        if not any(b == b2 or b2 in _above(b) for a2 in _above(a) for b2 in by_a.get(a2, ()))
    )


def _few(gap: tuple[int, int, int], size: int) -> bool:
    files, stray_bytes, unread = gap
    return 0 < files <= ALMOST_FILES and not unread and stray_bytes <= ALMOST_SHARE * size


def build(
    conn, exact: dict[bytes, str], threshold: int, progress: float = 15.0
) -> tuple[list[Collection], int, int, int, list[Almost]]:
    """(collections, biggest first; how many more free less than `threshold`; how many
    folders that could go are smaller than `threshold`, and their allocated size; the folders
    that are almost subsets, biggest first). A folder to delete is listed only if it is at
    least `threshold` itself. `exact` maps each folder that shares its signature with another
    to that signature."""
    from dup import similar

    by_sig: dict[str, list[bytes]] = defaultdict(list)
    for path, sig in exact.items():
        by_sig[sig].append(path)
    same = [(paths[0], p) for paths in by_sig.values() for p in paths[1:]]
    pending: set[tuple[bytes, bytes]] = set()
    candidates = similar.contained(
        conn, min_size=threshold, min_share=1 - ALMOST_SHARE, progress=progress
    )
    for a, b, same_sig in candidates:
        if same_sig:
            same.append((a, b))
        else:
            pending.add((a, b))
    signed = _Classes()
    for a, b in same:
        signed.union(a, b)
    stats = store.dir_stats(conn, sorted({p for pair in [*same, *pending] for p in pair}))
    alloc = {p: s[2] for p, s in stats.items()}
    wrappers = {q for p in stats for q in _above(p) if q in stats and stats[q][1] == stats[p][1]}
    pending = {(a, b) for a, b in pending if a not in wrappers and b not in wrappers}
    counted: dict[tuple[bytes, bytes], tuple[int, int]] = {}
    gap: dict[tuple[bytes, bytes], tuple[int, int, int]] = {}

    def count(batch: list[tuple[bytes, bytes]]) -> None:
        for (a, b), row in zip(batch, store.set_relations(conn, batch), strict=True):
            gap[a, b], gap[b, a] = row[:3], row[3:]
            counted[a, b] = (row[0] + row[2], row[3] + row[5])

    store.prepare_sets(conn)
    try:
        while True:
            classes, members, supersets = _relations(same, counted)
            choice = _choose(classes, members, supersets, alloc, threshold)
            batch = _ready(pending, choice)
            if not batch:
                break
            if progress:
                logger.info(f"report: counting the files of {len(batch):,} pairs of folders")
            count(batch)
            pending.difference_update(batch)
        listed = [(t, choice.keeper[t]) for t in choice.targets() if t in stats]
        count(
            [
                (t, k)
                for t, k in listed
                if signed.find(t) != signed.find(k)
                and (t, k) not in counted
                and (k, t) not in counted
            ]
        )
        near = sorted(
            (pair for pair, g in gap.items() if pair[0] in stats and _few(g, stats[pair[0]][3])),
            key=lambda pair: (-alloc[pair[0]], len(pair[0]), pair[0], gap[pair]),
        )
        almost = []
        for a, b in near:
            h = choice.holder(b)
            if h is None or h not in stats or alloc[a] < threshold or not choice.can_go(a):
                continue
            if h == a or h in _above(a) or a in _above(h):
                continue
            if (a, h) not in gap:
                count([(a, h)])
            files, stray_bytes, unread = gap[a, h]
            if unread or files > ALMOST_FILES:
                continue
            choice.take(a, h)
            if files:
                almost.append(Almost(a, stats[a][1], stats[a][2], h, files, stray_bytes))
            else:
                listed.append((a, h))
        strays = store.set_strays(conn, [(n.path, n.inside) for n in almost])
        for n, names in zip(almost, strays, strict=True):
            n.names = names[:NAMED]
    finally:
        store.drop_sets(conn)

    found: dict[bytes, Collection] = {}
    small = small_bytes = 0
    for t, k in listed:
        if signed.find(t) == signed.find(k):
            t_alone, k_alone = 0, 0
        elif (t, k) in counted:
            t_alone, k_alone = counted[t, k]
        else:
            k_alone, t_alone = counted[k, t]
        if t_alone or k not in stats:
            continue
        if stats[t][2] < threshold:
            small += 1
            small_bytes += stats[t][2]
            continue
        keep = found.setdefault(k, Collection(k, stats[k][1], stats[k][2]))
        member = Member(t, stats[t][1], stats[t][2], k_alone)
        (keep.subsets if k_alone else keep.equals).append(member)
    result = sorted(found.values(), key=lambda c: c.path)
    groups = [
        [stats[p][0] for p in (c.path, *(m.path for m in c.equals + c.subsets))] for c in result
    ]
    freed = store.freed_by_groups(conn, groups)
    for n, c in enumerate(result):
        c.freed = freed[n]
        c.equals.sort(key=lambda m: (-m.alloc, m.path))
        c.subsets.sort(key=lambda m: (-m.alloc, m.path))
    big = sorted((c for c in result if c.freed >= threshold), key=lambda c: (-c.freed, c.path))
    rows = [m.path for c in big for m in c.equals + c.subsets]
    for n in almost:
        n.extra = n.alloc - sum(alloc[t] for t in rows if n.path in _above(t))
    return big, len(result) - len(big), small, small_bytes, almost
