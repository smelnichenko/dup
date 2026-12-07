"""Several inputs in one index, disks that get unplugged, and device and inode numbers that
change between scans. Fake disks make each test "disk" folder a mount point."""

import os
import shutil

import pytest

from conftest import blob, make_project, write
from dup import DupError, cli, dirsig, hashing, inputs, report, scan, store
from dup.inputs import Disks


class FakeDisks(Disks):
    """Folders that count as mounted disks until a test unplugs them."""

    def __init__(self, *mounts):
        self.mounts = {os.fsencode(m) for m in mounts}

    def is_mount(self, path):
        return os.fsencode(path) in self.mounts

    def unplug(self, path):
        self.mounts.discard(os.fsencode(path))

    def plug(self, path):
        self.mounts.add(os.fsencode(path))


def setup_disks(tmp_path):
    hdd1, hdd2 = tmp_path / "hdd1", tmp_path / "hdd2"
    make_project(hdd1 / "photos")
    shutil.copytree(hdd1 / "photos", hdd2 / "backup" / "photos")
    write(hdd2 / "backup" / "extra.bin", blob(7, 4000))
    disks = FakeDisks(hdd1, hdd2)
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    return conn, disks, hdd1, hdd2


def scan_one(conn, path, disks):
    return scan.scan(conn, [inputs.plain(path, disks)], disks=disks, progress=0)


def scan_both(conn, disks, hdd1, hdd2):
    both = [inputs.plain(hdd1, disks), inputs.plain(hdd2, disks)]
    return scan.scan(conn, both, disks=disks, progress=0)


def full_hash(conn, path):
    return conn.execute(
        "SELECT i.full_hash FROM entries e JOIN inodes i ON i.fs = e.fs AND i.ino = e.ino"
        " WHERE e.path = ?",
        (os.fsencode(path),),
    ).fetchone()[0]


def finish(conn, disks, force=False):
    hashing.hash_files(conn, cores=1, progress=0, disks=disks)
    dirsig.compute(conn, progress=0, force=force)
    return report.build(conn, min_size=0)


def interrupt_after(monkeypatch, folders: int):
    """Make the next scan stop after listing this many folders; returns the undo."""
    monkeypatch.setattr(scan, "CHECKPOINT_EVERY", 0.0)
    original = scan._Scanner.listed
    calls = {"n": 0}

    def listed(self, item, error):
        calls["n"] += 1
        if calls["n"] > folders:
            raise KeyboardInterrupt
        return original(self, item, error)

    monkeypatch.setattr(scan._Scanner, "listed", listed)
    return lambda: monkeypatch.setattr(scan._Scanner, "listed", original)


def test_inputs_accumulate_and_a_rescan_leaves_the_others_alone(tmp_path):
    conn, disks, hdd1, hdd2 = setup_disks(tmp_path)
    scan_one(conn, hdd1, disks)
    scan_one(conn, hdd2, disks)  # a later scan adds; it doesn't replace hdd1
    rep = finish(conn, disks)
    assert [sorted(g.paths) for g in rep.groups] == [
        sorted([os.fsencode(hdd1 / "photos"), os.fsencode(hdd2 / "backup" / "photos")])
    ]
    kept = full_hash(conn, hdd1 / "photos" / "src" / "big.bin")
    assert kept is not None

    write(hdd2 / "new.bin", blob(8, 1234))
    scan_one(conn, hdd2, disks)
    paths = {p for (p,) in conn.execute("SELECT path FROM inputs").fetchall()}
    assert paths == {os.fsencode(hdd1), os.fsencode(hdd2)}
    assert full_hash(conn, hdd1 / "photos" / "src" / "big.bin") == kept  # not rehashed
    assert store.remaining(conn) == 0


def test_overlapping_inputs_are_refused(tmp_path):
    conn, disks, hdd1, _ = setup_disks(tmp_path)
    scan_one(conn, hdd1, disks)
    with pytest.raises(DupError, match="inside"):
        scan_one(conn, hdd1 / "photos", disks)
    (tmp_path / "x").mkdir()
    with pytest.raises(DupError, match="inside"):
        scan_one(conn, tmp_path, disks)


def test_rescanning_an_unmounted_disk_is_refused(tmp_path):
    conn, disks, hdd1, _ = setup_disks(tmp_path)
    scan_one(conn, hdd1, disks)
    files_before = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    disks.unplug(hdd1)  # its folder is now just a folder on the disk it was mounted on
    with pytest.raises(DupError, match="Is the disk mounted"):
        scan_one(conn, hdd1, disks)
    assert conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == files_before
    # Forgetting it, then scanning, accepts the folder as it is now.
    scan.forget(conn, [str(hdd1)])
    scan_one(conn, hdd1, disks)
    disks.plug(hdd1)  # and the other way round: a disk now hides what was scanned
    with pytest.raises(DupError, match="a disk is mounted on it"):
        scan_one(conn, hdd1, disks)


def test_scan_all_skips_unplugged_disks(tmp_path):
    conn, disks, hdd1, hdd2 = setup_disks(tmp_path)
    scan_both(conn, disks, hdd1, hdd2)
    disks.unplug(hdd2)
    shutil.rmtree(hdd1 / "photos" / "assets")
    rescan = cli._rescan_all(conn, set(), disks)
    assert [i.path for i in rescan] == [os.fsencode(hdd1)]


def test_hashing_waits_for_unplugged_disks_and_force_stays_conservative(tmp_path):
    conn, disks, hdd1, hdd2 = setup_disks(tmp_path)
    scan_both(conn, disks, hdd1, hdd2)
    disks.unplug(hdd2)
    stats = hashing.hash_files(conn, cores=1, progress=0, disks=disks)
    assert stats.offline > 0 and stats.offline_inputs == [os.fsencode(hdd2)]
    assert store.remaining(conn) > 0
    with pytest.raises(DupError, match="hashing isn't finished"):
        dirsig.compute(conn, progress=0)
    assert finish(conn, disks, force=True).groups == []  # missed, never invented

    disks.plug(hdd2)
    assert len(finish(conn, disks).groups) == 1


def test_a_rescan_keeps_hashes_when_every_inode_number_has_changed(tmp_path):
    """Hashes are kept by path, size and mtime, so nothing is read again."""
    conn, disks, hdd1, hdd2 = setup_disks(tmp_path)
    scan_both(conn, disks, hdd1, hdd2)
    assert len(finish(conn, disks).groups) == 1
    big = hdd2 / "backup" / "photos" / "src" / "big.bin"
    kept = full_hash(conn, big)
    assert kept is not None

    for folder, _, names in os.walk(hdd2):  # new inode numbers, the same files
        for name in names:
            path = os.path.join(folder, name)
            shutil.copy2(path, path + ".tmp")
            os.replace(path + ".tmp", path)
    scan_one(conn, hdd2, disks)
    assert full_hash(conn, big) == kept
    assert hashing.hash_files(conn, cores=1, progress=0, disks=disks).bytes_read == 0
    assert len(finish(conn, disks).groups) == 1
    n_fs = conn.execute("SELECT COUNT(DISTINCT fs) FROM inodes").fetchone()[0]
    assert n_fs == 2  # nothing is left under the first scan's disk number


def test_a_different_disk_at_the_same_path_gets_no_old_hashes(tmp_path):
    """Nothing but the path says which disk is mounted. Files that differ in size or mtime
    from what was there are hashed afresh, so no duplicate is invented."""
    conn, disks, hdd1, hdd2 = setup_disks(tmp_path)
    scan_both(conn, disks, hdd1, hdd2)
    assert len(finish(conn, disks).groups) == 1
    shutil.rmtree(hdd2)  # "another disk" at hdd2: same names and sizes, other contents
    for src in hdd1.rglob("*"):
        if src.is_file():
            write(hdd2 / "backup" / src.relative_to(hdd1), blob(99, src.stat().st_size))
    scan_one(conn, hdd2, disks)
    big = hdd2 / "backup" / "photos" / "src" / "big.bin"
    assert full_hash(conn, big) is None  # its mtime is new: the old hash isn't trusted
    assert finish(conn, disks).groups == []


def test_hardlinks_are_one_file_inside_an_input_only(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "x", blob(1, 3000))
    os.link(a / "x", a / "x2")
    b.mkdir()
    os.link(a / "x", b / "x")
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    disks = FakeDisks()
    scan.scan(conn, [inputs.plain(a, disks), inputs.plain(b, disks)], disks=disks, progress=0)
    assert conn.execute("SELECT COUNT(*) FROM inodes").fetchone()[0] == 2  # one per input


def test_forget_removes_an_input_and_its_inodes(tmp_path):
    conn, disks, hdd1, hdd2 = setup_disks(tmp_path)
    scan_both(conn, disks, hdd1, hdd2)
    assert scan.forget(conn, [str(hdd2)]) == [os.fsencode(hdd2)]
    assert (hdd2 / "backup" / "extra.bin").exists()  # nothing on the disk was touched
    assert conn.execute("SELECT COUNT(DISTINCT fs) FROM entries").fetchone()[0] == 1
    n = conn.execute(
        "SELECT COUNT(*) FROM inodes i WHERE NOT EXISTS"
        " (SELECT 1 FROM entries e WHERE e.fs = i.fs AND e.ino = i.ino)"
    ).fetchone()[0]
    assert n == 0
    with pytest.raises(DupError, match="isn't an input"):
        scan.forget(conn, [str(hdd2)])


def test_short_names_tell_inputs_apart():
    names = report.short_names([b"/tank/data", b"/mnt/hdd1", b"/mnt/a/backup", b"/m/b/backup"])
    assert names == {
        b"/tank/data": b"data",
        b"/mnt/hdd1": b"hdd1",
        b"/mnt/a/backup": b"a/backup",
        b"/m/b/backup": b"b/backup",
    }
    assert report.short_names([b"/"]) == {b"/": b"/"}


def test_cli_with_several_inputs(tmp_path, pipeline, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    make_project(a / "photos")
    shutil.copytree(a / "photos", b / "pics")
    write(b / "x.bin", blob(3, 9000))
    pipeline.all(str(a), str(b))
    capsys.readouterr()
    assert pipeline.run("status") == 0
    out = capsys.readouterr().out
    assert "inputs:   2" in out and out.count("connected") == 2
    assert pipeline.run("report", "--min-size", "0") == 0
    out = capsys.readouterr().out
    assert "for 2 inputs:" in out
    conn = pipeline.conn()
    listed = report.areas(conn, report.build(conn, min_size=0))
    conn.close()
    assert [a.label for a in listed] == ["a/photos", "b/pics"]  # led by each input's name;
    # both are copies as a whole, so no sub-folder is listed under them
    assert pipeline.run("forget", str(b)) == 0
    assert pipeline.run("report") == 2  # dirsig must run again after the inputs change


def test_our_files_stay_out_of_every_input(tmp_path):
    data, other = tmp_path / "data", tmp_path / "hdd"
    for d in (data / "backups", other):
        d.mkdir(parents=True)
    write(data / "backups" / "f", b"x" * 100)
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    scan_one(conn, data / "backups", FakeDisks())
    with pytest.raises(DupError, match="inside the input"):
        scan.check_output(conn, data / "backups" / "index.duckdb")
    with pytest.raises(DupError, match="inside the input"):
        scan.check_output(conn, data / "backups" / "sub" / "page.html", "report file")
    scan.check_output(conn, data / "index.duckdb")  # beside the input is fine
    scan.check_output(conn, other / "index.duckdb")


def test_an_interrupted_scan_resumes_only_with_its_disk_in_place(tmp_path, monkeypatch):
    conn, disks, hdd1, hdd2 = setup_disks(tmp_path)
    scan_one(conn, hdd2, disks)
    undo = interrupt_after(monkeypatch, 2)
    with pytest.raises(KeyboardInterrupt):
        scan_one(conn, hdd1, disks)
    undo()

    scan.forget(conn, [str(hdd2)])  # forgetting another input leaves the interrupted scan

    disks.unplug(hdd1)
    with pytest.raises(DupError, match="was being scanned"):
        scan_one(conn, hdd1, disks)
    disks.plug(hdd1)
    (stats,) = scan_one(conn, hdd1, disks)
    assert stats.resumed and stats.files > 0


def test_a_resumed_scan_numbers_its_disks_anew(tmp_path, monkeypatch):
    """After an interruption the device and inode numbers may mean something else, so nothing
    listed before is matched with anything listed after. Hardlinks are still one file: files
    get their disk in pass 2, where the links of one file are examined side by side."""
    conn, disks, hdd1, _ = setup_disks(tmp_path)
    os.link(hdd1 / "photos" / "readme.txt", hdd1 / "photos" / "src" / "lib" / "readme.link")
    undo = interrupt_after(monkeypatch, 2)
    with pytest.raises(KeyboardInterrupt):
        scan_one(conn, hdd1, disks)
    undo()
    (stats,) = scan_one(conn, hdd1, disks)
    assert stats.resumed
    dirs, files = (
        {
            fs
            for (fs,) in conn.execute(
                f"SELECT DISTINCT fs FROM entries WHERE kind {op} 'd'"
            ).fetchall()
        }
        for op in ("=", "<>")
    )
    assert len(dirs) == 2 and len(files) == 1  # folders from both runs, files from the second
    n_files, n_inodes = conn.execute(
        "SELECT (SELECT COUNT(*) FROM entries WHERE kind = 'f'), (SELECT COUNT(*) FROM inodes)"
    ).fetchone()
    assert n_inodes == n_files - 1  # the hardlink is one file


def test_an_input_replaced_by_a_link_is_not_scanned_twice(tmp_path, capsys):
    """The files moved to another disk and a link was left behind. Following it would add the
    same files as a second input and report them as two copies, with the link as the keeper."""
    data, big = tmp_path / "data", tmp_path / "bigdisk"
    make_project(data / "photos")
    big.mkdir()
    conn = store.connect(tmp_path / "index.duckdb", create=True)
    disks = FakeDisks()
    scan_one(conn, data / "photos", disks)
    shutil.move(data / "photos", big / "photos")
    (data / "photos").symlink_to(big / "photos")

    assert scan.online_inputs(conn, disks) == set()  # no longer where it was scanned
    assert cli._rescan_all(conn, set(), disks) == []
    assert "is now a link to" in capsys.readouterr().err
    with pytest.raises(DupError, match="is now a link to"):
        scan_one(conn, big / "photos", disks)

    # `forget` takes the path as typed, which is the stored one, not where it leads now
    assert scan.forget(conn, [str(data / "photos")]) == [os.fsencode(data / "photos")]
    scan_one(conn, big / "photos", disks)
    assert [p for (p,) in conn.execute("SELECT path FROM inputs").fetchall()] == [
        os.fsencode(big / "photos")
    ]
