"""Name Cleanup: a file with both a BPM Relabel and a Non-ASCII finding."""
import pytest

pytest.importorskip("pypinyin")

from s4converter import config, core


@pytest.fixture
def lib(tmp_path):
    folder = tmp_path / "My Samples"
    folder.mkdir()
    big = b"x" * (config.BPM_RELABEL_MAX_ONESHOT_BYTES + 1)   # past the one-shot size filter
    for bpm in (112, 135):
        (folder / f"{bpm} Wang Wen - Long Xi 龙西 intro.wav").write_bytes(big)
    return tmp_path, folder


def scan(base):
    f = core.scan_bpm_relabel(base, only_new=False)
    f += core.scan_phase_7(base, only_new=False)
    core.link_name_findings(f)
    return f


def names(folder):
    return sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))


def test_scan_shows_final_name_on_non_ascii_row(lib):
    base, _ = lib
    f = scan(base)
    non_ascii = [x for x in f if x.phase == 7]
    assert len(non_ascii) == 2
    for x in non_ascii:
        assert "bpm" in x.target and x.target.isascii(), x.target
        assert "own_target" in x.extra


def test_both_renames_apply_in_one_batch(lib):
    base, folder = lib
    f = scan(base)
    assert sorted(x.phase for x in f) == [6, 6, 7, 7]
    renamed = {}
    results = [core.apply_name_finding(x, x.target, renamed) for x in f]
    assert results == [True] * 4
    assert names(folder) == ["112bpm Wang Wen Long Xi longxi intro.wav",
                             "135bpm Wang Wen Long Xi longxi intro.wav"]


def test_non_ascii_alone_when_bpm_row_unchecked(lib):
    base, folder = lib
    f = [x for x in scan(base) if x.phase == 7]
    renamed = {}
    assert all(core.apply_name_finding(x, x.target, renamed) for x in f)
    for n in names(folder):
        assert n.isascii() and "bpm" not in n, n   # no BPM label sneaks in


def test_hand_edited_name_wins(lib):
    base, folder = lib
    f = scan(base)
    renamed = {}
    for x in f:
        edited = "my own name" if (x.phase == 7 and x.current.startswith("112")) else x.target
        assert core.apply_name_finding(x, edited, renamed)
    assert "my own name.wav" in names(folder)
