"""Checkpointed scans: an interrupted scan resumes from its last checkpoint, and until a scan
finishes, the index (and any previous scan of the folder) is untouched."""

import concurrent.futures
import os
import shutil
import time

import pytest

from conftest import blob, make_project, write
from dup import scan, store
from dup.cli import main
from dup.inputs import Disks, plain


def tree_with_many_folders(root, n=12):
    for i in range(n):
        make_project(root / f"part{i:02d}", seed=i * 10)
    return root


def snapshot(conn):
    """(path, kind, size, parent path) of every finished entry, independent of ids."""
    return sorted(
        conn.execute(
            "SELECT e.path, e.kind, e.size, p.path FROM entries e"
            " LEFT JOIN entries p ON p.id = e.parent"
        ).fetchall()
    )


def counts(conn):
    return {
        t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        for t in ("entries", "inputs", "scans", "scan_names", "scan_stats", "scan_stack")
    }


@pytest.fixture
def interrupt_after(monkeypatch):
    """Make scans checkpoint at every chance and raise Ctrl-C after `n` listed folders."""

    def arm(n):
        monkeypatch.setattr(scan, "CHECKPOINT_EVERY", 0.0)
        original = scan._Scanner.listed
        calls = {"n": 0}

        def listed(self, item, error):
            calls["n"] += 1
            if calls["n"] > n:
                raise KeyboardInterrupt
            return original(self, item, error)

        monkeypatch.setattr(scan._Scanner, "listed", listed)
        return lambda: monkeypatch.setattr(scan._Scanner, "listed", original)

    return arm


def run_scan(path, tree, **kw):
    conn = store.connect(path, create=True)
    try:
        return conn, scan.scan(conn, [plain(tree, Disks())], progress=0, cores=2, **kw)
    except BaseException:
        conn.close()
        raise


def test_interrupted_scan_resumes_to_the_same_result(tmp_path, interrupt_after):
    tree = tree_with_many_folders(tmp_path / "tree")
    clean, _ = run_scan(tmp_path / "clean.duckdb", tree)

    disarm = interrupt_after(10)
    with pytest.raises(KeyboardInterrupt):
        run_scan(tmp_path / "index.duckdb", tree)
    conn = store.connect(tmp_path / "index.duckdb")
    c = counts(conn)
    assert c["entries"] == 0 and c["inputs"] == 0  # nothing visible to other stages yet
    assert c["scans"] == 1 and c["scan_names"] > 0 and c["scan_stack"] > 0
    # every queued folder kept its inode number, so the resumed pass 1 keeps disk order
    assert conn.execute("SELECT count(d_ino) FROM scan_stack").fetchone()[0] == c["scan_stack"]
    conn.close()

    disarm()
    conn, (stats,) = run_scan(tmp_path / "index.duckdb", tree)
    assert stats.resumed
    assert snapshot(conn) == snapshot(clean)
    c = counts(conn)
    assert c["scans"] == c["scan_names"] == c["scan_stats"] == c["scan_stack"] == 0
    total = conn.execute("SELECT files, dirs FROM inputs").fetchone()
    assert total == (stats.files, stats.dirs) == (clean.execute(
        "SELECT files, dirs FROM inputs").fetchone())  # fmt: skip


def test_an_interrupted_rescan_leaves_the_previous_scan_intact(tmp_path, interrupt_after):
    tree = tree_with_many_folders(tmp_path / "tree")
    conn, _ = run_scan(tmp_path / "index.duckdb", tree)
    before = snapshot(conn)
    conn.close()
    shutil.rmtree(tree / "part00")
    write(tree / "new" / "file.bin", blob(1, 5000))

    disarm = interrupt_after(5)
    with pytest.raises(KeyboardInterrupt):
        run_scan(tmp_path / "index.duckdb", tree)
    conn = store.connect(tmp_path / "index.duckdb")
    assert snapshot(conn) == before
    conn.close()

    disarm()
    conn, _ = run_scan(tmp_path / "index.duckdb", tree)
    paths = {p for p, *_ in snapshot(conn)}
    assert os.fsencode(tree / "new" / "file.bin") in paths
    assert not any(b"/part00" in p for p in paths)


def test_restart_and_forget_discard_an_interrupted_scan(tmp_path, interrupt_after):
    tree = tree_with_many_folders(tmp_path / "tree", n=4)
    disarm = interrupt_after(3)
    with pytest.raises(KeyboardInterrupt):
        run_scan(tmp_path / "index.duckdb", tree)
    disarm()
    conn, (stats,) = run_scan(tmp_path / "index.duckdb", tree, restart=True)
    assert not stats.resumed
    assert counts(conn)["scans"] == 0
    conn.close()

    disarm = interrupt_after(3)
    with pytest.raises(KeyboardInterrupt):
        run_scan(tmp_path / "other.duckdb", tree)
    disarm()
    conn = store.connect(tmp_path / "other.duckdb")
    assert scan.forget(conn, [str(tree)]) == [os.fsencode(tree)]
    assert counts(conn) == dict.fromkeys(
        ("entries", "inputs", "scans", "scan_names", "scan_stats", "scan_stack"), 0
    )


def test_interrupt_before_the_first_checkpoint_leaves_nothing(tmp_path, monkeypatch):
    tree = tree_with_many_folders(tmp_path / "tree", n=2)
    monkeypatch.setattr(scan, "CHECKPOINT_EVERY", 3600.0)

    def boom(self, item, error):
        raise KeyboardInterrupt

    monkeypatch.setattr(scan._Scanner, "listed", boom)
    with pytest.raises(KeyboardInterrupt):
        run_scan(tmp_path / "index.duckdb", tree)
    conn = store.connect(tmp_path / "index.duckdb")
    assert counts(conn)["scans"] == 0


def test_status_shows_an_interrupted_scan(tmp_path, interrupt_after, capsys):
    tree = tree_with_many_folders(tmp_path / "tree", n=4)
    path = tmp_path / "index.duckdb"
    interrupt_after(3)
    assert main(["scan", str(tree), "--db", str(path), "--progress", "0"]) == 130
    capsys.readouterr()
    assert main(["status", "--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "INTERRUPTED SCAN" in out and "resumes it" in out


def test_an_interruption_while_examining_files_resumes_there(tmp_path, monkeypatch):
    """Interrupted in pass 2 (stat), the scan resumes in pass 2: pass 1 isn't redone."""
    tree = tree_with_many_folders(tmp_path / "tree")
    clean, _ = run_scan(tmp_path / "clean.duckdb", tree)

    monkeypatch.setattr(scan, "CHECKPOINT_EVERY", 0.0)
    monkeypatch.setattr(scan, "STAT_CHUNK", 4)
    original = scan._Scanner.stated
    original_append = store.append_scan_stats
    saved = []

    def append_scan_stats(conn, columns):
        saved.append(len(columns[0]))
        return original_append(conn, columns)

    def stated(self, row):
        # Stop once a checkpoint has saved some results. How many results arrive before the
        # first checkpoint depends on how fast the workers are, so a fixed count won't do.
        if saved:
            raise KeyboardInterrupt
        return original(self, row)

    monkeypatch.setattr(store, "append_scan_stats", append_scan_stats)
    monkeypatch.setattr(scan._Scanner, "stated", stated)
    with pytest.raises(KeyboardInterrupt):
        run_scan(tmp_path / "index.duckdb", tree)
    monkeypatch.setattr(store, "append_scan_stats", original_append)
    conn = store.connect(tmp_path / "index.duckdb")
    (pending,) = store.pending_scans(conn)
    path, phase, names, left, stat_done, _, _ = pending
    assert phase == "stat" and left == 0 and 0 < stat_done < names
    conn.close()

    monkeypatch.setattr(scan._Scanner, "stated", original)
    listed = []
    original_listed = scan._Scanner.listed
    monkeypatch.setattr(
        scan._Scanner, "listed", lambda self, *a: listed.append(1) or original_listed(self, *a)
    )
    conn, (stats,) = run_scan(tmp_path / "index.duckdb", tree)
    assert stats.resumed and not listed  # no folder was listed again
    assert snapshot(conn) == snapshot(clean)


def test_files_are_examined_in_inode_order(tmp_path):
    """Pass 2 works through the names in (disk, inode number) order."""
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    scan_id = store.create_scan(conn, b"/x", True, "now")
    d_inos = [50, 7, 900, 3, 120]
    store.append_scan_names(
        conn,
        [[scan_id] * 6, [1, 2, 3, 4, 5, 6], [None, 1, 1, 1, 1, 1],
         [b"x", b"a", b"b", b"c", b"d", b"e"], [b"/x", b"/x/a", b"/x/b", b"/x/c", b"/x/d", b"/x/e"],
         ["d", "f", "f", "f", "f", "f"], [1] * 6, [10, None, None, None, None, None],
         [None, *d_inos], [0, 1, 1, 1, 1, 1], [None] * 6],
    )  # fmt: skip
    left, total = store.prepare_stat_todo(conn, scan_id)
    assert (left, total) == (5, 5)
    ids = [entry_id for _, entry_id, _ in store.stat_todo_page(conn, 0, 100)]
    assert ids == [5, 3, 2, 6, 4]  # d_ino 3, 7, 50, 120, 900


def test_each_disk_of_a_scan_is_examined_in_its_own_inode_order(tmp_path):
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    scan_id = store.create_scan(conn, b"/x", False, "now")
    one, two = store.next_disk_id(conn), store.next_disk_id(conn)
    # (id, parent, disk, d_ino)
    rows = [(11, 10, one, 900), (12, 10, one, 5), (21, 20, two, 1), (22, 20, two, 700),
            (31, 30, one, 40), (32, 30, one, 2)]  # fmt: skip
    cols = [[scan_id] * 6, [r[0] for r in rows], [r[1] for r in rows],
            [b"n%d" % r[0] for r in rows], [b"/x/%d" % r[0] for r in rows], ["f"] * 6,
            [r[2] for r in rows], [None] * 6, [r[3] for r in rows], [2] * 6,
            [None] * 6]  # fmt: skip
    store.append_scan_names(conn, cols)
    store.prepare_stat_todo(conn, scan_id)
    ids = [entry_id for _, entry_id, _ in store.stat_todo_page(conn, 0, 100)]
    assert ids == [32, 12, 31, 11, 21, 22]  # disk one by inode number, then disk two


def test_stopping_kills_busy_workers_at_once():
    """A worker busy for minutes (a huge file, a stuck filesystem) doesn't hold up a stop."""
    with pytest.raises(KeyboardInterrupt), scan.worker_pool(2) as pool:
        futures = [pool.submit(time.sleep, 120) for _ in range(2)]
        procs = list(pool._processes.values())  # the private attribute worker_pool relies on
        start = time.monotonic()
        raise KeyboardInterrupt
    for proc in procs:
        proc.join(10)
    assert time.monotonic() - start < 10
    assert not any(proc.is_alive() for proc in procs)
    concurrent.futures.wait(futures, timeout=10)  # the pool marks them failed shortly after
    assert all(f.done() for f in futures)


def test_hardlinks_stay_one_file_after_an_interruption_in_each_pass(
    tmp_path, monkeypatch, interrupt_after
):
    """Every run of a scan numbers the disks anew. A snapshot tree of hardlinks listed partly
    before and partly after the first interruption, and examined across the second, used to
    come out as separate files: copies that seem to free space."""
    tree = tmp_path / "tree"
    make_project(tree / "daily.0")
    for n in range(1, 7):
        shutil.copytree(tree / "daily.0", tree / f"daily.{n}", copy_function=os.link)
    clean, _ = run_scan(tmp_path / "clean.duckdb", tree)
    distinct = clean.execute("SELECT count(*) FROM inodes").fetchone()[0]
    clean.close()

    undo = interrupt_after(4)  # pass 1
    with pytest.raises(KeyboardInterrupt):
        run_scan(tmp_path / "index.duckdb", tree)
    undo()
    monkeypatch.setattr(scan, "STAT_CHUNK", 3)
    original = scan._Scanner.stated
    original_append = store.append_scan_stats
    saved = []

    def append_scan_stats(conn, columns):
        saved.append(len(columns[0]))
        return original_append(conn, columns)

    def stated(self, row):
        if saved:  # a checkpoint has saved part of pass 2
            raise KeyboardInterrupt
        return original(self, row)

    monkeypatch.setattr(store, "append_scan_stats", append_scan_stats)
    monkeypatch.setattr(scan._Scanner, "stated", stated)
    with pytest.raises(KeyboardInterrupt):  # pass 2
        run_scan(tmp_path / "index.duckdb", tree)
    monkeypatch.setattr(scan._Scanner, "stated", original)
    monkeypatch.setattr(store, "append_scan_stats", original_append)

    conn, (stats,) = run_scan(tmp_path / "index.duckdb", tree)
    assert stats.resumed
    assert conn.execute("SELECT count(*) FROM inodes").fetchone()[0] == distinct
    conn.close()
