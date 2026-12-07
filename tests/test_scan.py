import os

import pytest

from conftest import blob, scan_dirs, write
from dup import DupError, hashing, inputs, scan, store, workers
from dup.inputs import Disks


def do_scan(tmp_path, tree):
    return scan_dirs(tmp_path / "index.duckdb", tree)


def test_records_entries_with_live_paths_and_kinds(tmp_path):
    tree = tmp_path / "tree"
    write(tree / "a" / "f.txt", b"hello")
    os.symlink("a/f.txt", tree / "link")
    os.mkfifo(tree / "pipe")
    conn = do_scan(tmp_path, tree)
    rows = {
        os.path.relpath(p, os.fsencode(tree)): (kind, size, target)
        for p, kind, size, target in conn.execute(
            "SELECT path, kind, size, target FROM entries"
        ).fetchall()
    }
    assert rows[b"."] == ("d", None, None)
    assert rows[b"a"] == ("d", None, None)
    assert rows[b"a/f.txt"] == ("f", 5, None)
    assert rows[b"link"] == ("l", None, b"a/f.txt")
    assert rows[b"pipe"][0] == "o"


def test_symlinks_are_not_followed(tmp_path):
    tree = tmp_path / "tree"
    write(tmp_path / "outside" / "secret.bin", b"x" * 100)
    tree.mkdir()
    os.symlink(tmp_path / "outside", tree / "out")
    conn = do_scan(tmp_path, tree)
    paths = [p for (p,) in conn.execute("SELECT path FROM entries").fetchall()]
    assert not any(p.endswith(b"secret.bin") for p in paths)


def test_non_utf8_names_are_kept_as_bytes(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    raw = os.path.join(os.fsencode(tree), b"caf\xe9.txt")
    try:
        with open(raw, "wb") as f:
            f.write(b"data")
    except OSError:
        pytest.skip("this system takes no name that isn't UTF-8")
    conn = do_scan(tmp_path, tree)
    names = [n for (n,) in conn.execute("SELECT name FROM entries WHERE kind = 'f'").fetchall()]
    assert names == [b"caf\xe9.txt"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
def test_unreadable_directory_is_recorded_not_fatal(tmp_path):
    tree = tmp_path / "tree"
    write(tree / "locked" / "f", b"x")
    write(tree / "open" / "g", b"y")
    os.chmod(tree / "locked", 0)
    try:
        conn = do_scan(tmp_path, tree)
    finally:
        os.chmod(tree / "locked", 0o755)
    errors = dict(
        conn.execute("SELECT name, error FROM entries WHERE error IS NOT NULL").fetchall()
    )
    assert b"locked" in errors
    assert "Permission denied" in errors[b"locked"]
    assert conn.execute("SELECT 1 FROM entries WHERE name = ?", (b"g",)).fetchone()


def test_refuses_database_inside_scanned_tree(tmp_path):
    (tmp_path / "tree").mkdir()
    with pytest.raises(DupError, match="inside"):
        scan.check_location(tmp_path / "tree" / "index.duckdb", [os.fsencode(tmp_path)])
    scan.check_location(tmp_path / "index.duckdb", [os.fsencode(tmp_path / "tree")])


def test_refuses_nested_roots(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    with pytest.raises(DupError, match="inside"):
        inputs.resolve([str(tmp_path / "a"), str(tmp_path / "a" / "b")], Disks())


def test_rescan_replaces_entries(tmp_path):
    tree = tmp_path / "tree"
    write(tree / "one", b"1")
    conn = do_scan(tmp_path, tree)
    (tree / "one").unlink()
    write(tree / "two", b"2")
    scan.scan(conn, [inputs.plain(tree, Disks())], progress=0)
    names = {n for (n,) in conn.execute("SELECT name FROM entries WHERE kind = 'f'").fetchall()}
    assert names == {b"two"}
    assert conn.execute("SELECT COUNT(*) FROM inodes").fetchone()[0] == 1


def _entries(conn):
    """(path, kind, size, parent path) for every entry, independent of ids and order."""
    return sorted(
        conn.execute(
            "SELECT e.path, e.kind, e.size, p.path FROM entries e"
            " LEFT JOIN entries p ON p.id = e.parent"
        ).fetchall()
    )


def test_parallel_walk_records_the_same_entries(tmp_path):
    tree = tmp_path / "tree"
    for d in range(6):
        for f in range(40):
            write(tree / f"d{d}" / f"sub{f % 3}" / f"f{f}", b"x" * (d * 100 + f))
    os.symlink("d0/sub0/f0", tree / "link")
    results = []
    for cores in (1, 4):
        conn = store.connect(tmp_path / f"index{cores}.duckdb", create=True)
        scan.scan(conn, [inputs.plain(tree, Disks())], progress=0, cores=cores)
        results.append(_entries(conn))
    assert results[0] == results[1]
    assert len(results[0]) == 1 + 6 + 18 + 240 + 1


def test_big_folder_is_split_across_stat_tasks(tmp_path):
    tree = tmp_path / "tree"
    n = 3 * workers.STAT_CHUNK + 10
    for i in range(n):
        write(tree / "big" / f"f{i:04d}", b"y")
    (tree / "big" / "inner").mkdir()
    write(tree / "big" / "inner" / "deep", b"z")
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    scan.scan(conn, [inputs.plain(tree, Disks())], progress=0, cores=4)
    big = os.fsencode(tree / "big")
    children = conn.execute(
        "SELECT COUNT(*) FROM entries e JOIN entries p ON p.id = e.parent WHERE p.path = ?", (big,)
    ).fetchone()[0]
    assert children == n + 1
    deep = conn.execute(
        "SELECT p.path FROM entries e JOIN entries p ON p.id = e.parent WHERE e.name = ?",
        (b"deep",),
    ).fetchone()
    assert deep == (os.path.join(big, b"inner"),)


def test_a_file_that_becomes_a_folder_between_the_passes_is_marked(tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    write(tree / "a" / "f.txt", b"hello")
    write(tree / "a" / "g.txt", b"world")
    original = scan._Scanner.stat_pass

    def stat_pass(self):
        (tree / "a" / "g.txt").unlink()
        (tree / "a" / "g.txt").mkdir()  # only possible on a live filesystem
        return original(self)

    monkeypatch.setattr(scan._Scanner, "stat_pass", stat_pass)
    conn = do_scan(tmp_path, tree)
    rows = dict(conn.execute("SELECT name, kind FROM entries WHERE kind <> 'd'").fetchall())
    assert rows == {b"f.txt": "f", b"g.txt": "x"}
    error = conn.execute("SELECT error FROM entries WHERE name = ?", [b"g.txt"]).fetchone()[0]
    assert "changed during scan" in error


def test_folder_queue_sweeps_in_inode_order_and_wraps():
    def item(entry_id, d_ino, fs=1):
        return (entry_id, None, b"n", b"/p", fs, 1, d_ino)

    q = scan.FolderQueue([item(1, 50), item(2, 10), item(3, 30)])
    assert [q.pop()[6] for _ in range(2)] == [10, 30]
    q.push(item(4, 5))  # behind the current position: waits for the next sweep
    q.push(item(5, 40))  # ahead: served in this sweep
    assert [q.pop()[6] for _ in range(3)] == [40, 50, 5]
    assert len(q) == 0
    q2 = scan.FolderQueue([item(1, 7, fs=2), item(2, 900, fs=1)])
    assert [q2.pop()[4] for _ in range(2)] == [1, 2]  # filesystem first


KEPT = (  # entries, and how many of them have a hash
    "SELECT count(*), count(i.full_hash) FROM entries e LEFT JOIN inodes i"
    " ON i.fs = e.fs AND i.ino = e.ino AND e.kind = 'f'"
)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_a_rescan_that_reads_less_replaces_nothing(tmp_path):
    """A rescan without the access the first scan had (no sudo, say) used to drop the files it
    couldn't reach, with their hashes, and exit 0."""
    tree = tmp_path / "tree"
    write(tree / "open" / "a", blob(1, 5000))
    write(tree / "private" / "b", blob(1, 5000))
    conn = do_scan(tmp_path, tree)
    hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    before = conn.execute(KEPT).fetchone()
    os.chmod(tree / "private", 0)
    try:
        with pytest.raises(DupError, match="read less than the last one"):
            scan.scan(conn, [inputs.plain(tree, Disks())], progress=0)
        after = conn.execute(KEPT).fetchone()
        assert after == before and before[1] == 2
        assert conn.execute("SELECT count(*) FROM scans").fetchone()[0] == 0  # dropped, not kept
        scan.scan(conn, [inputs.plain(tree, Disks())], progress=0, accept_missing=True)
        assert conn.execute("SELECT count(*) FROM entries WHERE kind = 'f'").fetchone()[0] == 1
    finally:
        os.chmod(tree / "private", 0o755)


def test_a_rescan_of_a_folder_that_lost_all_its_files_is_refused(tmp_path):
    tree = tmp_path / "tree"
    write(tree / "a", blob(1, 5000))
    conn = do_scan(tmp_path, tree)
    (tree / "a").unlink()  # what an empty mount point looks like
    with pytest.raises(DupError, match="has none now"):
        scan.scan(conn, [inputs.plain(tree, Disks())], progress=0)
    assert conn.execute("SELECT count(*) FROM entries WHERE kind = 'f'").fetchone()[0] == 1


def test_a_disk_no_longer_mounted_inside_an_input_is_noticed(tmp_path):
    """Inside the last scan, `pool/child` was another disk (its own number) with files. Now it
    is an empty folder on its parent's disk: the child isn't mounted."""
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    conn.execute(
        "INSERT INTO inputs (path, scanned_at, dirs, files, bytes, errors)"
        " VALUES ('/pool'::BLOB, 'then', 2, 1, 5, 0)"
    )
    for row in [
        (1, None, b"pool", b"/pool", "d", 1, 1, 4, 0),
        (2, 1, b"child", b"/pool/child", "d", 1, 2, 4, 1),
        (3, 2, b"f", b"/pool/child/f", "f", 1, 2, 9, 2),
        (4, 1, b"g", b"/pool/g", "f", 1, 1, 10, 1),
    ]:
        conn.execute(
            "INSERT INTO entries (id, parent, name, path, kind, input, fs, ino, depth)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    scan_id = store.create_scan(conn, b"/pool", True, "now")
    store.append_scan_names(
        conn,
        [[scan_id] * 3, [11, 12, 13], [None, 11, 11], [b"pool", b"child", b"g"],
         [b"/pool", b"/pool/child", b"/pool/g"], ["d", "d", "f"], [7, 7, 7], [4, 55, None],
         [None, 55, 10], [0, 1, 1], [None] * 3],
    )  # fmt: skip
    store.append_scan_stats(
        conn, [[scan_id], [13], ["f"], [7], [10], [5], [512], [1], [None], [None], [1]]
    )
    assert store.scan_losses(conn, scan_id, b"/pool") == [
        (b"/pool/child", "held another disk last time and is empty now")
    ]
