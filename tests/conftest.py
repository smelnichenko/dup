import json
import os
import random
from pathlib import Path

import pytest

from dup import inputs, scan, store
from dup.cli import main
from dup.inputs import Disks


def pytest_configure(config):
    """--basetemp (set in pyproject.toml) is inside the gitignored .scratch/, which a fresh
    clone doesn't have, and pytest creates only the last folder of the path."""
    if config.option.basetemp:
        Path(config.option.basetemp).parent.mkdir(parents=True, exist_ok=True)


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def blob(seed: int, size: int) -> bytes:
    return random.Random(seed).randbytes(size)


def make_project(root: Path, seed: int = 0) -> Path:
    """A small nested tree with files of several sizes, deterministic for a given seed."""
    write(root / "readme.txt", blob(seed, 1000))
    write(root / "src" / "main.c", blob(seed + 1, 5000))
    write(root / "src" / "big.bin", blob(seed + 2, 300_000))
    write(root / "src" / "lib" / "util.c", blob(seed + 3, 7000))
    write(root / "assets" / "photo.jpg", blob(seed + 4, 200_000))
    return root


def scan_dirs(db_path: Path, *trees: Path, disks: Disks | None = None):
    """Scan folders as inputs of the index at db_path; returns an open connection."""
    disks = disks or Disks()
    conn = store.connect(db_path, create=True)
    scan.scan(conn, [inputs.plain(t, disks) for t in trees], disks=disks, progress=0)
    return conn


class Pipeline:
    def __init__(self, tmp_path: Path):
        self.db = tmp_path / "index.duckdb"

    def run(self, *args: str) -> int:
        return main([*args, "--db", str(self.db)])

    def all(self, *targets: str, names: bool = False, hash_all: bool = False) -> None:
        assert self.run("scan", *targets, "--progress", "0") == 0
        assert self.run("hash", "--progress", "0", *(["--all"] if hash_all else [])) == 0
        extra = ["--with-names"] if names else []
        assert self.run("dirsig", "--progress", "0", *extra) == 0

    def report(self, capsys, *args: str) -> dict:
        capsys.readouterr()
        assert self.run("report", "--format", "json", "--min-size", "0", *args) == 0
        return json.loads(capsys.readouterr().out)

    def conn(self):
        return store.connect(self.db)


@pytest.fixture
def pipeline(tmp_path):
    return Pipeline(tmp_path)


def group_paths(report: dict, base: Path) -> list[list[str]]:
    """Each group's paths, relative to base, sorted."""
    out = []
    for g in report["groups"]:
        out.append(sorted(os.path.relpath(p, base) for p in g["paths"]))
    return out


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
