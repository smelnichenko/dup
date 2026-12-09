"""Partly duplicate folders: how much of folder A's contents is also somewhere in folder B.

Contents are distinct file contents weighted by bytes; names and layout don't matter, and
empty files don't count. Comparing full file lists of every pair of folders wouldn't scale,
so each folder gets a byte-weighted sample of its contents:

  key   F<full hash> for a file with one; I<fs>:<inode> for a file that matches nothing else
        (only its hardlinks share that); E<entry id> for an unreadable one
  rank  -ln(u) / size, where u comes from hashing the key: the same key always gets the same
        rank, and bigger files get smaller ranks
  sample: the K smallest ranks among a folder's contents ("bottom-k" sampling)

A parent's sample is the bottom K of its children's samples plus its own files. DuckDB
computes this one depth level at a time from the deepest, for all folders of a level in one
query; only the samples of big folders (--min-size) are kept. Then every sampled key is
looked up exactly: all its copies, and the big folders holding each.

The share of A in B is the weighted fraction of A's sample found in B, using the
Horvitz-Thompson weight w / (1 - exp(-w * tau)) of bottom-k sampling with exponential ranks
(tau is the (K+1)-th smallest rank). A folder with at most K distinct contents is computed
exactly. With K = 256 an estimate is typically within a few percentage points.
"""

import csv
import json
import logging
import math
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass

from dup import store
from dup.report import InputInfo, load_inputs
from dup.util import Ticker, fmt_bytes, show_path

logger = logging.getLogger(__name__)


K = 256
SPECIFIC_TOLERANCE = 0.01  # a sub-folder holding this much less of A still counts as "as much"


@dataclass
class Pair:
    a: bytes
    b: bytes
    a_bytes: int  # apparent size of each folder
    b_bytes: int
    a_in_b: float  # share of A's contents found in B
    b_in_a: float
    shared: int  # ≈ bytes of A's contents that are also in B
    frees: int  # ≈ bytes deleting A would free of that (less when A's files are hardlinks)
    exact: bool  # a_in_b was computed from all of A's contents, not a sample
    b_exact: bool


@dataclass
class SimilarReport:
    inputs: list[InputInfo]
    min_size: int
    min_share: float
    compared: int  # big folders compared
    pairs: list[Pair]
    total_pairs: int  # before --limit
    unhashed: int = 0  # files with a shared size left unhashed by the hash scope


def _samples(conn, k: int, max_depth: int,
             progress: float) -> dict[int, list[tuple[float, str, int]]]:  # fmt: skip
    """Bottom-(k+1) samples of the big folders, smallest rank first, built one depth level at
    a time from the deepest."""
    ticker = Ticker(progress)
    for depth in range(max_depth, -1, -1):
        store.sample_level(conn, depth, k + 1)
        if ticker.due():
            logger.info(f"sampling folders: depth {depth} of {max_depth}")
    samples: dict[int, list[tuple[float, str, int]]] = defaultdict(list)
    for d, key, rank, size in store.collect_samples(conn):
        samples[d].append((rank, key, size))
    return samples


def _scores(
    samples: dict[int, list[tuple[float, str, int]]],
    copies: dict[str, list[tuple[tuple[int, int], int | None]]],
    chain: dict[int, frozenset[int]],
    k: int,
) -> tuple[dict[int, dict[int, tuple[float, float, float]]], dict[int, bool]]:
    """For each big folder A: {B: (share of A in B, ≈shared bytes, ≈freed bytes)}."""
    scores: dict[int, dict[int, tuple[float, float, float]]] = {}
    exact: dict[int, bool] = {}
    none: frozenset[int] = frozenset()
    for a, sample in samples.items():
        tau = sample[k][0] if len(sample) > k else math.inf
        exact[a] = len(sample) <= k
        shared: dict[int, float] = defaultdict(float)
        frees: dict[int, float] = defaultdict(float)
        total = 0.0
        for _, key, size in sample[:k]:
            w = size if tau == math.inf else size / -math.expm1(-size * tau)
            total += w
            rows = copies.get(key)
            if not rows:
                continue
            holders: set[int] = set()
            inside: set[tuple[int, int]] = set()
            outside: set[tuple[int, int]] = set()
            for inode, bg in rows:
                ch = chain[bg] if bg is not None else none
                if a in ch:
                    inside.add(inode)
                else:
                    outside.add(inode)
                    holders |= ch
            own = not (inside & outside)  # A's copy doesn't share storage with anything outside
            for b in holders - chain[a]:  # never A's own ancestors
                shared[b] += w
                if own:
                    frees[b] += w
        if total > 0:
            scores[a] = {b: (s / total, s, frees[b]) for b, s in shared.items()}
    return scores, exact


def _measure(conn, min_size: int, k: int, progress: float):
    """Sample every big folder and look its sample up: (info, chain, scores, exact), where
    info is {id: (path, bytes, sig)}, chain[d] is d with its big ancestors, and scores and
    exact are what `_scores` returns."""
    info = store.big_dirs(conn, min_size)
    try:
        max_depth = store.prepare_similar(conn, list(info))
        samples = _samples(conn, k, max_depth, progress)
        big_parent = store.nearest_big_ancestors(conn, max_depth)
        copies: dict[str, list[tuple[tuple[int, int], int | None]]] = defaultdict(list)
        for key, fs, ino, big in store.sampled_copies(conn, k):
            copies[key].append(((fs, ino), big))
    finally:
        store.drop_similar(conn)
    for d in info:
        samples.setdefault(d, [])
        big_parent.setdefault(d, None)

    chain: dict[int, frozenset[int]] = {}
    for d in big_parent:
        up, node = [], d
        while node is not None:
            up.append(node)
            node = big_parent[node]
        chain[d] = frozenset(up)
    scores, exact = _scores(samples, copies, chain, k)
    return info, chain, scores, exact


def contained(
    conn, *, min_size: int, min_share: float = 1.0, k: int = K, progress: float = 15.0
) -> list[tuple[bytes, bytes, bool]]:
    """Candidate subsets for `report`: (a, b, same signature) where at least `min_share` of
    the sampled content of the big folder a also has a copy in the big folder b, neither is
    inside the other, and no folder inside b holds as much of it. A sample can only propose:
    it says nothing about the files it left out, nor about how many copies each side has.
    `report` counts those."""
    info, chain, scores, _ = _measure(conn, min_size, k, progress)
    pairs: list[tuple[bytes, bytes, bool]] = []
    for a, row in scores.items():
        held = {b: s for b, (s, _, _) in row.items() if s >= min_share - 1e-9 and a not in chain[b]}
        for b, s in held.items():
            inner = (s2 for b2, s2 in held.items() if b2 != b and b in chain[b2])
            if not any(s2 >= s - 1e-9 for s2 in inner):
                pairs.append((info[a][0], info[b][0], info[a][2] == info[b][2]))
    return sorted(pairs)


def build(
    conn,
    *,
    min_size: int,
    min_share: float,
    limit: int | None = None,
    k: int = K,
    progress: float = 15.0,
) -> SimilarReport:
    store.require_signatures(conn)
    inputs = load_inputs(conn)
    info, chain, scores, exact = _measure(conn, min_size, k, progress)

    def share(a: int, b: int) -> float:
        return scores.get(a, {}).get(b, (0.0, 0.0, 0.0))[0]

    # Exact copies count as the same folder. Their parents count as each copy's parents
    # (`around`), and a pair that only restates one ("FTP is in arch/FTP/XP" when arch/FTP is
    # an exact copy of FTP; "arch is in FTP/XP" when arch holds an exact copy of FTP/XP)
    # belongs to `report`, like an exact pair.
    copies_of: dict[str, list[int]] = defaultdict(list)
    for d, (_, _, sig) in info.items():
        copies_of[sig].append(d)

    def nested(x: int, y: int) -> bool:
        return x in chain[y] or y in chain[x]

    def restates_a_copy(a: int, b: int) -> bool:
        return any(x != b and nested(x, b) for x in copies_of[info[a][2]] if x != a) or any(
            y != a and nested(y, a) for y in copies_of[info[b][2]] if y != b
        )

    def for_report(a: int, b: int) -> bool:
        return info[a][2] == info[b][2] or restates_a_copy(a, b)

    # Pairs for `report` take part in both filters below, so that coarser restatements of
    # them ("photos is in laptop", when laptop/Pictures is an exact copy of photos) are
    # dropped too; they are removed at the end.
    qualifying = {
        (a, b) for a, row in scores.items() for b, (s, _, _) in row.items() if s >= min_share
    }
    # The most specific container: drop B when a folder inside it holds as much of A.
    by_a: dict[int, list[int]] = defaultdict(list)
    for a, b in qualifying:
        by_a[a].append(b)
    specific = {
        (a, b)
        for a, b in qualifying
        if not any(
            b2 != b and b in chain[b2] and share(a, b2) >= share(a, b) - SPECIFIC_TOLERANCE
            for b2 in by_a[a]
        )
    }
    # The largest contained folder: drop (A, B) when a bigger pair (A2, B2) already covers
    # it, with A inside A2 and B inside B2, in either direction. Two near-duplicate backups
    # then aren't followed by their near-duplicate sub-folders. Through an exact copy only for
    # the same B: "W is in Archive" covers "Important is in Archive" when W holds an exact
    # copy of Important, but a pair of siblings inside a copied tree is news of its own.
    kept_by_a: dict[int, list[int]] = defaultdict(list)
    for a, b in specific:
        kept_by_a[a].append(b)

    def covered(a: int, b: int) -> bool:
        if any(b2 in chain[b] for a2 in chain[a] - {a} for b2 in kept_by_a.get(a2, ())):
            return True
        copies = (c for c in copies_of[info[a][2]] if c != a)
        return any(
            b in kept_by_a.get(a2, ()) and not for_report(a2, b)  # a real finding covers
            for c in copies
            for a2 in chain[c] - {c}
        )

    kept = {
        (a, b)
        for a, b in specific
        if not for_report(a, b) and not covered(a, b) and not covered(b, a)
    }
    # One line per fact: pairs between exact copies of the same two folders say the same.
    first: dict[tuple[str, str], tuple[int, int]] = {}
    for a, b in sorted(kept, key=lambda p: (len(info[p[0]][0]) + len(info[p[1]][0]), p)):
        first.setdefault((info[a][2], info[b][2]), (a, b))
    kept = set(first.values())

    def lead(x: int, y: int) -> tuple[float, float, bytes]:
        """Sort key for showing "x is in y" rather than "y is in x": more shared bytes, then
        the fuller share (folders counted exactly share the same bytes both ways), then the
        path, so the result doesn't depend on the order the folders were scanned in."""
        s, shared_bytes, _ = scores[x][y]
        return (-shared_bytes, -s, info[x][0])

    pairs: list[Pair] = []
    done: set[tuple[int, int]] = set()
    for a, b in kept:
        if (a, b) in done:
            continue
        done |= {(a, b), (b, a)}
        if (b, a) in kept and lead(b, a) < lead(a, b):
            a, b = b, a
        s, shared_bytes, freed = scores[a][b]
        pairs.append(
            Pair(
                a=info[a][0],
                b=info[b][0],
                a_bytes=info[a][1],
                b_bytes=info[b][1],
                a_in_b=s,
                b_in_a=share(b, a),
                shared=round(shared_bytes),
                frees=round(freed),
                exact=exact[a],
                b_exact=exact[b],
            )
        )
    pairs.sort(key=lambda p: (-p.shared, p.a))
    total = len(pairs)
    return SimilarReport(
        unhashed=store.scope_summary(conn).unhashed,
        inputs=inputs,
        min_size=min_size,
        min_share=min_share,
        compared=len(info),
        pairs=pairs[:limit] if limit is not None else pairs,
        total_pairs=total,
    )


def _pct(share: float, exact: bool) -> str:
    value = f"{math.floor(share * 100 + 1e-9)}%" if exact else f"{round(share * 100)}%"
    return value if exact else "≈" + value


def write_text(rep: SimilarReport, out=None) -> None:
    out = out or sys.stdout
    where = show_path(rep.inputs[0].path) if len(rep.inputs) == 1 else f"{len(rep.inputs)} inputs"
    print(f"dup similar for {where}", file=out)
    print(
        f"Folders of at least {fmt_bytes(rep.min_size)} whose contents are at least"
        f" {round(rep.min_share * 100)}% inside another folder, biggest overlap first.\n"
        "Shares count distinct file contents by bytes, ignoring names and layout. '≈' marks"
        " an estimate from a sample (typically within a few points).",
        file=out,
    )
    print(file=out)
    if not rep.pairs:
        print(f"No such folders among the {rep.compared:,} compared.", file=out)
    # One entry per folder A, listing every folder its contents are in.
    by_a: dict[bytes, list[Pair]] = {}
    for p in rep.pairs:  # already biggest first, so entries come out in that order too
        by_a.setdefault(p.a, []).append(p)
    width = len(str(len(by_a)))
    pad = " " * (width + 4)
    for rank, (a, pairs) in enumerate(by_a.items(), 1):
        print(f"{rank:>{width}}. {show_path(a)} ({fmt_bytes(pairs[0].a_bytes)})", file=out)
        for p in pairs:
            line = (
                f"{pad}{_pct(p.a_in_b, p.exact)} is in {show_path(p.b)}"
                f" ({fmt_bytes(p.b_bytes)}; {_pct(p.b_in_a, p.b_exact)} of that is in the"
                f" first) · ≈{fmt_bytes(p.shared)} shared"
            )
            if p.frees < 0.98 * p.shared:
                line += (
                    f", but deleting the first frees only ≈{fmt_bytes(p.frees)}: the rest is"
                    " hardlinked into the second"
                )
            print(line, file=out)
    if rep.pairs and len(rep.pairs) < rep.total_pairs:
        print(f"\nShowing {len(rep.pairs)} of {rep.total_pairs} pairs.", file=out)
    if rep.unhashed:
        print(
            f"\n{rep.unhashed:,} files with a shared size weren't hashed, so"
            " shares can be underestimated (never overestimated). `dup hash --all` hashes"
            " them.",
            file=out,
        )


def write_json(rep: SimilarReport, out=None) -> None:
    out = out or sys.stdout
    data = asdict(rep)
    for inp in data["inputs"]:
        inp["path"] = show_path(inp["path"])
    for p in data["pairs"]:
        p["a"], p["b"] = show_path(p["a"]), show_path(p["b"])
    json.dump(data, out, indent=2)
    out.write("\n")


def write_csv(rep: SimilarReport, out=None) -> None:
    out = out or sys.stdout
    w = csv.writer(out)
    w.writerow(["a", "b", "a_bytes", "b_bytes", "a_in_b", "b_in_a", "shared", "frees", "exact"])
    for p in rep.pairs:
        w.writerow(
            [show_path(p.a), show_path(p.b), p.a_bytes, p.b_bytes, f"{p.a_in_b:.4f}",
             f"{p.b_in_a:.4f}", p.shared, p.frees, int(p.exact and p.b_exact)]
        )  # fmt: skip
