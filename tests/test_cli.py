import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

from conftest import make_project, write
from dup.cli import main


def test_end_to_end_text_report(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "photos")
    shutil.copytree(base / "photos", base / "backup" / "photos-2021")
    pipeline.all(str(base))
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0") == 0
    out = capsys.readouterr().out
    grid = [[cell.strip() for cell in line.split("│")[1:3]] for line in out.splitlines()]
    grid = [cells for cells in grid if len(cells) == 2]
    assert grid[0] == ["Identical folders", "Size"]
    assert [cells[0] for cells in grid[1:]] == ["photos", "backup/photos-2021"]
    assert grid[1][1].endswith("KiB") and grid[2][1] == ""
    assert "Contained in" not in out
    assert " could be freed\n1 folder\n" in out


def test_csv_report_has_one_row_per_copy(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    pipeline.all(str(base))
    capsys.readouterr()
    assert pipeline.run("report", "--format", "csv", "--min-size", "0") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "alloc,folder,also_in,relation,files,other_files,except"
    (row,) = lines[1:]
    assert row.split(",")[1:4] == [str(base / "b"), str(base / "a"), "identical"]


def test_non_utf8_path_is_shown_escaped(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    raw = os.path.join(os.fsencode(base), b"caf\xe9")
    make_project(base / "plain")
    try:
        shutil.copytree(base / "plain", os.fsdecode(raw))
    except OSError:
        pytest.skip("this system takes no name that isn't UTF-8")
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    assert any("caf\\xe9" in p for p in rep["groups"][0]["paths"])


def test_status_walks_through_the_stages(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    assert pipeline.run("scan", str(base), "--progress", "0") == 0
    capsys.readouterr()
    pipeline.run("status")
    out = capsys.readouterr().out
    assert "not started for this scan" in out and "needs a run" in out
    pipeline.run("hash", "--progress", "0")
    pipeline.run("dirsig", "--progress", "0")
    capsys.readouterr()
    pipeline.run("status")
    out = capsys.readouterr().out
    assert "hashing:  complete" in out and "up to date (names ignored)" in out


def test_errors_are_one_line_messages(tmp_path, pipeline, capsys):
    assert pipeline.run("report") == 2
    assert "run `dup scan` first" in capsys.readouterr().err
    assert pipeline.run("scan", str(tmp_path)) == 2  # the db would be inside the tree
    assert "somewhere that isn't scanned" in capsys.readouterr().err


def test_ctrl_c_inside_a_database_query_is_reported_as_an_interrupt(tmp_path, monkeypatch, capsys):
    from dup import cli

    def interrupted(conn, *args, **kwargs):
        raise RuntimeError("Query interrupted")

    tree = tmp_path / "tree"
    tree.mkdir()
    monkeypatch.setattr(cli.scan, "scan", interrupted)
    assert cli.main(["scan", str(tree), "--db", str(tmp_path / "i.duckdb")]) == 130
    assert "scan interrupted" in capsys.readouterr().err


def test_scan_all_without_an_index_creates_nothing(tmp_path, capsys):
    db = tmp_path / "nowhere.duckdb"
    assert main(["scan", "--all", "--db", str(db)]) == 2
    assert "no index at" in capsys.readouterr().err and not db.exists()


def test_scan_all_with_nothing_connected_says_so(tmp_path, pipeline, capsys):
    tree = tmp_path / "tree"
    write(tree / "a", b"x" * 10)
    assert pipeline.run("scan", str(tree), "--progress", "0") == 0
    shutil.rmtree(tree)
    capsys.readouterr()
    assert pipeline.run("scan", "--all", "--progress", "0") == 0
    assert "nothing to scan" in capsys.readouterr().err


def test_zero_cores_is_refused(tmp_path, capsys):
    with pytest.raises(SystemExit):
        main(["hash", "-j", "0", "--db", str(tmp_path / "x.duckdb")])
    assert "at least 1 core" in capsys.readouterr().err


def test_a_plain_kill_stops_dup_like_ctrl_c(tmp_path):
    """SIGTERM must reach the same clean-up as Ctrl-C, or the workers are left running."""
    code = (
        "import time, dup.cli as c; c.main = lambda: time.sleep(60);"
        " print('up', flush=True); c.run()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    assert proc.stdout.readline().strip() == "up"
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=20)
    assert proc.returncode == 130 and "interrupted" in err


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAS_COMMAND = os.path.exists(os.path.join(ROOT, "dup.sh")) and (
    os.path.exists(os.path.join(ROOT, ".venv", "bin", "dup")) or shutil.which("dup")
)


@pytest.mark.skipif(not HAS_COMMAND, reason="dup isn't installed as a command here")
def test_the_whole_pass_script_scans_and_reports(tmp_path):
    base = tmp_path / "pool"
    make_project(base / "photos")
    shutil.copytree(base / "photos", base / "backup" / "photos-2021")
    script = os.path.join(ROOT, "dup.sh")
    env = {**os.environ, "MIN_SIZE": "0"}
    first = subprocess.run(
        ["sh", script, str(base)], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert first.returncode == 0, first.stderr
    assert "Identical folders" in first.stdout and "photos-2021" in first.stdout
    assert (tmp_path / "dup.duckdb").exists()

    shutil.copytree(base / "photos", base / "third")
    again = subprocess.run(["sh", script], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert again.returncode == 0, again.stderr
    assert "third" in again.stdout and "2 folders" in again.stdout
