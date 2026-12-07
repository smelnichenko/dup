import sqlite3
import subprocess
import sys

import pytest

from conftest import blob, scan_dirs, write
from dup import DupError, hashing, store


def test_a_locked_index_gives_a_clear_message(tmp_path):
    path = tmp_path / "index.duckdb"
    store.connect(path, create=True).close()
    holder = subprocess.Popen(
        [sys.executable, "-c",
         f"import duckdb, sys, time; c = duckdb.connect({str(path)!r}); print('ready', flush=True);"
         " sys.stdin.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(DupError, match="in use by another dup process"):
            store.connect(path)
    finally:
        holder.communicate("")


def test_an_old_sqlite_index_is_refused(tmp_path):
    path = tmp_path / "dup.sqlite"
    sqlite3.connect(path).execute("CREATE TABLE meta (key TEXT, value TEXT)")
    with pytest.raises(DupError, match="older dup"):
        store.connect(path)


def test_hash_results_of_an_interrupted_run_are_kept(tmp_path):
    """Results appended to hash_results but never merged (a killed run) are merged by the next
    command that reads hashes, and results for a file that changed since are dropped."""
    tree = tmp_path / "t"
    write(tree / "a", b"x" * 5000)
    write(tree / "b", b"x" * 5000)
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    rows = conn.execute("SELECT fs, ino, size, mtime_ns FROM inodes ORDER BY ino").fetchall()
    (fs, ino, size, mtime), (fs2, ino2, size2, mtime2) = rows
    store.append(
        conn,
        "hash_results",
        store.RESULT_COLUMNS,
        [[fs, fs2], [ino, ino2], [size, size2], [mtime, mtime2 + 1], [b"p" * 16, b"q" * 16],
         [b"f" * 32, b"g" * 32], [None, None]],
    )  # fmt: skip
    assert store.fold_hashes(conn) == 2
    got = dict(conn.execute("SELECT ino, full_hash FROM inodes").fetchall())
    assert got[ino] == b"f" * 32
    assert got[ino2] is None  # its mtime didn't match: the file changed since
    assert conn.execute("SELECT count(*) FROM hash_results").fetchone()[0] == 0


def test_bulk_append_handles_nulls_bytes_and_big_inode_numbers(tmp_path):
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    conn.execute("CREATE TEMP TABLE t (a UBIGINT, b BLOB, c VARCHAR)")
    store.append(conn, "t", ("a", "b", "c"), [[2**64 - 1, 1], [b"\xff\x00", None], [None, None]])
    assert conn.execute("SELECT * FROM t ORDER BY a").fetchall() == [
        (1, None, None),
        (2**64 - 1, b"\xff\x00", None),
    ]


def test_hashing_runs_in_worker_processes(tmp_path):
    tree = tmp_path / "t"
    for i in range(40):  # same sizes so they're all candidates; enough for several batches
        write(tree / f"f{i}", blob(i % 5, 200_000))
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    stats = hashing.hash_files(conn, cores=4, progress=0, all_files=True)
    assert stats.errors == 0 and stats.partial_files == 40 and stats.full_files == 40
    distinct = conn.execute("SELECT count(DISTINCT full_hash) FROM inodes").fetchone()[0]
    assert distinct == 5
