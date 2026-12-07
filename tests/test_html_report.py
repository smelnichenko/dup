"""`report --format html`: the report as one static page."""

import shutil

from conftest import blob, make_project, write
from dup import report


def page(pipeline, min_size=0):
    conn = pipeline.conn()
    try:
        rep = report.build(conn, min_size=min_size)
        return rep, report.render_html(rep)
    finally:
        conn.close()


def test_the_page_is_static_and_escapes_names(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "a<script>alert(1)</script>&b")
    shutil.copytree(base / "a<script>alert(1)</script>&b", base / "copy")
    write(base / "copy" / "x", blob(77, 5000))
    pipeline.all(str(base), hash_all=True)
    rep, html = page(pipeline)
    assert "<script" not in html and "onclick" not in html
    assert "a&lt;script&gt;alert(1)&lt;/script&gt;&amp;b" in html
    assert "could be freed" in html and "What can be deleted" in html
    assert html.count('<td class="path">') == 2 * len(rep.rows) == 2
    assert '<th>Delete</th><th class="num">Size</th><th>Contained in</th>' in html
    assert "Identical to" not in html


def test_the_command_writes_a_file_and_refuses_one_inside_an_input(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    pipeline.all(str(base))
    out = tmp_path / "page.html"
    assert pipeline.run("report", "--format", "html", "-o", str(out), "--min-size", "0") == 0
    assert "Duplicate folders" in out.read_text() and "wrote" in capsys.readouterr().err
    assert pipeline.run("report", "--format", "html", "-o", str(base / "page.html")) == 2
    assert "somewhere that isn't scanned" in capsys.readouterr().err

    listing = tmp_path / "groups.csv"  # -o works for the other formats too
    assert pipeline.run("report", "--format", "csv", "-o", str(listing), "--min-size", "0") == 0
    assert listing.read_text().startswith("alloc,delete,also_in")
    assert pipeline.run("report", "--min-size", "0") == 0  # and without it: the screen
    assert "dup report for" in capsys.readouterr().out
