"""The hash scope: only files inside folders that could be exact duplicates are hashed."""

import random
import shutil

from conftest import blob, make_project, write
from dup import hashing, report, store


def build(pipeline, base):
    pipeline.all(str(base))
    return pipeline.conn()


def test_folders_with_unique_size_lists_are_not_read(tmp_path, pipeline):
    base = tmp_path / "pool"
    write(base / "u1" / "a", blob(1, 1000))  # u1 and u2 share a file size (1000) ...
    write(base / "u1" / "b", blob(2, 2000))
    write(base / "u2" / "c", blob(3, 1000))  # ... but not their lists of sizes
    write(base / "u2" / "d", blob(4, 3000))
    make_project(base / "d1")
    shutil.copytree(base / "d1", base / "d2")
    assert pipeline.run("scan", str(base), "--progress", "0") == 0
    conn = pipeline.conn()
    stats = hashing.hash_files(conn, cores=2, progress=0)
    assert stats.full_files == 10  # the 5 files of d1 and the 5 of d2, hashed directly
    unread = conn.execute(
        "SELECT count(*) FROM entries e JOIN inodes i ON i.fs = e.fs AND i.ino = e.ino"
        " WHERE e.name IN ('a', 'b', 'c', 'd') AND i.full_hash IS NULL AND i.partial IS NULL"
    ).fetchone()[0]
    assert unread == 4  # u1/u2 never read, though a and c share a size
    conn.close()
    assert pipeline.run("dirsig", "--progress", "0") == 0
    conn = pipeline.conn()
    groups = report.build(conn, min_size=0).groups
    assert [sorted(g.paths) for g in groups] == [
        sorted([str(base / "d1").encode(), str(base / "d2").encode()])
    ]


def test_same_sizes_different_content_is_hashed_and_not_a_duplicate(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "x")
    shutil.copytree(base / "x", base / "y")
    write(base / "y" / "src" / "main.c", blob(999, 5000))  # same size, other content
    conn = build(pipeline, base)
    in_scope = conn.execute("SELECT count(*) FROM inodes WHERE scope").fetchone()[0]
    assert in_scope == 10  # x and y have the same size lists: everything is a candidate
    assert store.remaining(conn) == 0
    paths = [sorted(g.paths) for g in report.build(conn, min_size=0).groups]
    assert sorted([str(base / "x").encode(), str(base / "y").encode()]) not in paths


def test_every_file_under_a_duplicate_folder_is_in_scope(tmp_path, pipeline):
    """The property that keeps `report` exact: hashing everything and hashing only the scope
    find the same duplicate folders, because every file under one is in the scope."""
    base = tmp_path / "pool"
    r = random.Random(7)
    for i in range(6):
        make_project(base / f"p{i}", seed=r.randint(0, 3))  # seeds repeat: some duplicates
        if r.random() < 0.5:
            write(base / f"p{i}" / "extra", blob(i, r.choice([1000, 5000, 7000])))
    conn = build(pipeline, base)
    scoped = sorted(sorted(g.paths) for g in report.build(conn, min_size=0).groups)
    outside = conn.execute(
        "SELECT count(*) FROM dirs d JOIN entries e ON e.parent = d.id JOIN inodes i"
        " ON i.fs = e.fs AND i.ino = e.ino WHERE e.kind = 'f' AND e.size > 0"
        " AND NOT i.scope AND d.sig IN (SELECT sig FROM dirs WHERE sig IS NOT NULL"
        " GROUP BY sig HAVING count(*) > 1)"
    ).fetchone()[0]
    assert outside == 0
    conn.close()
    assert pipeline.run("hash", "--all", "--progress", "0") == 0
    assert pipeline.run("dirsig", "--progress", "0") == 0
    conn = pipeline.conn()
    full = sorted(sorted(g.paths) for g in report.build(conn, min_size=0).groups)
    assert scoped == full and scoped


def test_scope_is_recomputed_after_the_inputs_change(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "a")
    write(base / "b" / "x", blob(5, 4000))
    conn = build(pipeline, base)
    assert conn.execute("SELECT count(*) FROM inodes WHERE scope").fetchone()[0] == 0
    conn.close()
    shutil.copytree(base / "a", tmp_path / "other" / "a-copy")
    assert pipeline.run("scan", str(tmp_path / "other"), "--progress", "0") == 0
    conn = pipeline.conn()
    assert store.ensure_hash_scope(conn)  # stale after the scan, so computed again
    assert conn.execute("SELECT count(*) FROM inodes WHERE scope").fetchone()[0] == 10


def test_scoped_hashing_reads_each_candidate_once_and_fully(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "d1")
    shutil.copytree(base / "d1", base / "d2")
    write(base / "u" / "x", blob(9, 1234))
    assert pipeline.run("scan", str(base), "--progress", "0") == 0
    conn = pipeline.conn()
    stats = hashing.hash_files(conn, cores=2, progress=0)
    d_bytes = 2 * sum(f.stat().st_size for f in (base / "d1").rglob("*") if f.is_file())
    assert stats.bytes_read == d_bytes and stats.full_files == 10 and stats.partial_files == 0
    assert conn.execute("SELECT count(*) FROM inodes WHERE partial IS NOT NULL").fetchone() == (0,)


def test_hash_all_after_scoped_still_matches_outside_files(tmp_path, pipeline):
    """A file outside the scope that's identical to a directly hashed one (full hash, no
    partial) still gets compared, and matched, by hash --all."""
    base = tmp_path / "pool"
    make_project(base / "d1")
    shutil.copytree(base / "d1", base / "d2")
    write(base / "u" / "copy.bin", (base / "d1" / "src" / "big.bin").read_bytes())
    write(base / "u" / "own.bin", blob(77, 4321))  # makes u's size list unique
    assert pipeline.run("scan", str(base), "--progress", "0") == 0
    assert pipeline.run("hash", "--progress", "0") == 0
    assert pipeline.run("hash", "--all", "--progress", "0") == 0
    conn = pipeline.conn()
    hashes = dict(
        conn.execute(
            "SELECT e.path, i.full_hash FROM entries e JOIN inodes i ON i.fs = e.fs"
            " AND i.ino = e.ino WHERE e.name IN ('big.bin', 'copy.bin')"
        ).fetchall()
    )
    assert len(set(hashes.values())) == 1 and None not in hashes.values()


def test_after_hash_all_nothing_in_scope_is_left_for_a_file_its_partial_hash_ruled_out(
    tmp_path, pipeline
):
    """a and b could be duplicates by their sizes. `hash --all` finds one pair of files equal
    and tells the other pair apart by their partial hashes, which settles it: `hash` has
    nothing more to read there and `dirsig` runs."""
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "same.bin", blob(1, 200_000))
    write(a / "other.bin", blob(2, 200_000))
    write(b / "copy.bin", blob(1, 200_000))
    write(b / "lookalike.bin", blob(3, 200_000))
    assert pipeline.run("scan", str(a), str(b), "--progress", "0") == 0
    assert pipeline.run("hash", "--all", "--progress", "0") == 0
    conn = pipeline.conn()
    store.ensure_hash_scope(conn)
    assert store.remaining(conn) == 0 and store.remaining(conn, all_files=True) == 0
    conn.close()
    assert pipeline.run("dirsig", "--progress", "0") == 0
