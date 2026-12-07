"""`report --format html`: the duplicate groups plus where they are, as one static page."""

import shutil

from conftest import blob, make_project, write
from dup import report


def page(pipeline, min_size=0):
    conn = pipeline.conn()
    try:
        rep = report.build(conn, min_size=min_size)
        listed = report.areas(conn, rep)
        return rep, listed, report.render_html(rep, listed)
    finally:
        conn.close()


def sample_pool(base):
    make_project(base / "share" / "photos", seed=1)
    make_project(base / "share" / "docs", seed=2)
    shutil.copytree(base / "share" / "photos", base / "backups" / "laptop" / "Pictures")
    shutil.copytree(base / "share" / "docs", base / "desktop" / "home" / "docs")
    write(base / "images" / "vol.img", blob(9, 400_000))


def test_areas_show_how_much_of_each_folder_has_a_copy(tmp_path, pipeline):
    base = tmp_path / "pool"
    sample_pool(base)
    pipeline.all(str(base))
    rep, listed, _ = page(pipeline)
    photos = next(c for c in rep.collections if c.path.endswith(b"/share/photos"))
    docs = next(c for c in rep.collections if c.path.endswith(b"/share/docs"))
    top = {a.label: a for a in listed if a.depth == 1}
    assert set(top) == {"share", "backups", "desktop", "images"}
    assert top["share"].copied == photos.alloc + docs.alloc
    assert top["images"].copied == 0 and top["images"].alloc > 0
    assert listed[0].label == "share"  # the folder with the most duplicated data leads
    sub = {a.label: a.copied for a in listed if a.depth == 2}
    assert sub == {
        "share/photos": photos.alloc,
        "share/docs": docs.alloc,
        "backups/laptop": photos.alloc,
        "desktop/home": docs.alloc,
    }


def test_a_listed_folder_inside_another_is_counted_once():
    """The sibling `a.b` sorts between `a` and `a/c`, which an earlier version let hide that
    `a` already covers `a/c`. A superset counts for its largest subset, never for more than
    the folder holds."""
    members = [(b"/p/top/a", 100, True), (b"/p/top/a.b", 30, True), (b"/p/top/a/c", 40, True)]
    assert report._copied(b"/p/top", 500, members) == 130
    assert report._copied(b"/p/top/a/c/deep", 7, members) == 7
    assert report._copied(b"/p/big", 50, [(b"/p/big", 80, False)]) == 50
    assert report._copied(b"/p/big/inner", 20, [(b"/p/big", 80, False)]) == 0


def test_a_folder_that_is_a_copy_itself_counts_in_full(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "photos" / "2019")
    make_project(base / "photos" / "2020", seed=5)
    shutil.copytree(base / "photos", base / "backup" / "Pictures")
    write(base / "backup" / "other.bin", blob(3, 9000))
    pipeline.all(str(base))
    _, listed, _ = page(pipeline)
    by = {a.label: a for a in listed}
    assert by["photos"].copied == by["photos"].alloc
    assert "photos/2019" not in by  # nothing is listed under a folder that is all copy
    assert by["backup/Pictures"].copied == by["photos"].alloc


def test_the_page_is_static_and_escapes_names(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "a<script>alert(1)</script>&b")
    shutil.copytree(base / "a<script>alert(1)</script>&b", base / "copy")
    write(base / "copy" / "x", blob(77, 5000))
    pipeline.all(str(base), hash_all=True)
    rep, _, html = page(pipeline)
    assert "<script" not in html and "onclick" not in html
    assert "a&lt;script&gt;alert(1)&lt;/script&gt;&amp;b" in html
    assert "could be freed" in html and "Folders to keep" in html and "Where they are" in html
    assert html.count('class="set"') == len(rep.collections) == 1
    assert "<caption>Subsets</caption>" in html and "<caption>Equal</caption>" not in html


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
    assert listing.read_text().startswith("rank,relation,files")
    assert pipeline.run("report", "--min-size", "0") == 0  # and without it: the screen
    assert "dup report for" in capsys.readouterr().out
