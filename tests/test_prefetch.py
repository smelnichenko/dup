"""Hash workers ask the filesystem to prefetch the files they'll read next."""

import os

import pytest

from conftest import blob, write
from dup import workers


def items_for(paths):
    out = []
    for p in paths:
        st = os.lstat(p)
        out.append((1, st.st_ino, st.st_size, st.st_mtime_ns, os.fsencode(p)))
    return out


def test_prefetch_ranges():
    big = 10 * workers.SMALL
    assert workers.prefetch_ranges("partial", 1000) == [(0, 1000)]
    assert workers.prefetch_ranges("partial", big) == [
        (0, workers.CHUNK),
        (big - workers.CHUNK, workers.CHUNK),
    ]
    assert workers.prefetch_ranges("direct", 1000) == [(0, 1000)]
    huge = 3 * workers.PREFETCH_PER_FILE
    assert workers.prefetch_ranges("full", huge) == [(0, workers.PREFETCH_PER_FILE)]


@pytest.mark.skipif(not hasattr(os, "posix_fadvise"), reason="no posix_fadvise on this system")
def test_lookahead_hints_and_same_hashes(tmp_path, monkeypatch):
    paths = []
    for i in range(40):
        p = tmp_path / f"f{i}"
        write(p, blob(i, 1000 + i * 3000))
        paths.append(p)
    items = items_for(paths)
    plain = {phase: workers.hash_batch(phase, items) for phase in ("partial", "direct")}

    hints, open_counts = [], []
    real_open = workers._open_checked
    opened = set()

    def counting_open(path, *a):
        f = real_open(path, *a)
        opened.add(f)
        real_close = f.close

        def close():
            opened.discard(f)
            real_close()

        f.close = close
        open_counts.append(len(opened))
        return f

    monkeypatch.setattr(workers, "_open_checked", counting_open)
    monkeypatch.setattr(workers.os, "posix_fadvise", lambda fd, off, n, adv: hints.append((off, n)))
    monkeypatch.setattr(workers, "AHEAD_FILES", 4)
    for phase in ("partial", "direct"):
        hints.clear()
        assert workers.hash_batch(phase, items) == plain[phase]
        assert len(hints) >= len(items)  # every file was announced before it was read
    assert max(open_counts) <= 4 + 2  # the window, the file being hashed, the one just opened
    assert not opened  # everything closed


def test_unopenable_and_changed_files_are_errors(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a, blob(1, 5000))
    write(b, blob(2, 5000))
    items = items_for([a, b])
    os.remove(a)
    write(b, blob(3, 6000))  # changed since the "scan"
    out = workers.hash_batch("direct", items)
    assert [r[6] is not None for r in out] == [True, True]
    assert "changed since scan" in out[1][6]
