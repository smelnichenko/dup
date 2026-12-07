import os
import shutil

from conftest import make_project


def test_end_to_end_text_report(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "photos")
    shutil.copytree(base / "photos", base / "backup" / "photos-2021")
    pipeline.all(str(base))
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0") == 0
    out = capsys.readouterr().out
    assert "1. frees" in out and "2 copies" in out
    assert str(base / "photos") in out and str(base / "backup" / "photos-2021") in out
    assert "renamed copies count as duplicates" in out


def test_csv_report_has_one_row_per_copy(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    pipeline.all(str(base))
    capsys.readouterr()
    assert pipeline.run("report", "--format", "csv", "--min-size", "0") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "rank,copies,files,bytes,alloc,freed,path"
    assert len(lines) == 3


def test_non_utf8_path_is_shown_escaped(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    raw = os.path.join(os.fsencode(base), b"caf\xe9")
    make_project(base / "plain")
    shutil.copytree(base / "plain", os.fsdecode(raw))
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
