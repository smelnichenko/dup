import json
import re
import shutil

from conftest import blob, make_project, write
from dup import graph


def build(pipeline, min_size=0):
    conn = pipeline.conn()
    try:
        return graph.build_data(conn, min_size=min_size, max_groups=500)
    finally:
        conn.close()


def view(data, depth, limit=30):
    v = data["views"][f"{depth}:{limit}"]
    by_label = {n["label"]: n for n in v["nodes"]}
    links = {
        tuple(sorted((v["nodes"][lk["a"]]["label"], v["nodes"][lk["b"]]["label"]))): lk
        for lk in v["links"]
    }
    return by_label, links


def sample_pool(base):
    make_project(base / "share" / "photos", seed=1)
    make_project(base / "share" / "docs", seed=2)
    shutil.copytree(base / "share" / "photos", base / "backups" / "laptop" / "Pictures")
    shutil.copytree(base / "share" / "docs", base / "desktop" / "home" / "docs")
    write(base / "images" / "vol.img", blob(9, 400_000))


def test_depth_1_areas_and_links(tmp_path, pipeline):
    base = tmp_path / "pool"
    sample_pool(base)
    pipeline.all(str(base))
    data = build(pipeline)
    nodes, links = view(data, 1)
    assert set(nodes) == {"share", "backups", "desktop", "images"}
    photos = next(g for g in data["groups"] if g["labels"][0] == "share/photos")
    docs = next(g for g in data["groups"] if g["labels"][0] == "share/docs")
    assert links[("backups", "share")]["bytes"] == photos["alloc"]
    assert links[("desktop", "share")]["bytes"] == docs["alloc"]
    assert ("backups", "desktop") not in links
    assert nodes["images"]["dup"] == 0 and nodes["images"]["size"] > 0
    assert nodes["share"]["dup"] == photos["alloc"] + docs["alloc"]
    assert data["total_freed"] == photos["freed"] + docs["freed"]


def test_duplicated_folder_above_the_depth_is_one_area(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "photos")  # a depth-1 folder, duplicated as a whole
    shutil.copytree(base / "photos", base / "backup" / "Pictures")
    write(base / "backup" / "other.bin", blob(3, 9000))
    pipeline.all(str(base))
    nodes, links = view(build(pipeline), 2)
    assert "photos" in nodes
    assert not any(label.startswith("photos/") for label in nodes)  # no nested areas
    assert ("backup/Pictures", "photos") in links


def test_small_areas_fold_into_other(tmp_path, pipeline):
    base = tmp_path / "pool"
    for i in range(10):
        make_project(base / f"area{i}" / "data", seed=i * 10)
    shutil.copytree(base / "area0" / "data", base / "area9" / "copy")
    pipeline.all(str(base))
    v = build(pipeline)["views"]["1:8"]
    assert len(v["nodes"]) == 8
    other = v["nodes"][-1]
    assert other["other"] and other["count"] == 3 and other["label"] == "Other (3 areas)"
    assert sum(n["size"] for n in v["nodes"]) == sum(
        n["size"] for n in build(pipeline)["views"]["1:30"]["nodes"]
    )


def test_html_embeds_data_safely(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "a</script><b>")
    shutil.copytree(base / "a</script><b>", base / "copy")
    write(base / "copy" / "x", blob(1, 5000))
    pipeline.all(str(base))
    html = graph.render_html(build(pipeline))
    assert html.count("</script>") == 2  # only the template's own two script elements
    payload = re.search(r'id="dup-data">(.*?)</script>', html, re.S).group(1)
    data = json.loads(payload)
    assert any("a</script><b>" in label for g in data["groups"] for label in g["labels"])


def test_graph_command_writes_file_and_refuses_the_pool(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    pipeline.all(str(base))
    out = tmp_path / "map.html"
    assert pipeline.run("graph", "-o", str(out), "--min-size", "0") == 0
    assert "Where the duplicates are" in out.read_text()
    assert pipeline.run("graph", "-o", str(base / "map.html")) == 2
    assert "somewhere that isn't scanned" in capsys.readouterr().err
