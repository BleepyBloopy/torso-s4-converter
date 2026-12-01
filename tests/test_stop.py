"""Stopping a scan: must stop quickly and must never mark unchecked folders clean."""
import threading
from pathlib import Path

from s4converter import core
from s4converter.cache import ProbeCache


def make_tree(base: Path, folders=5, files=3):
    for i in range(folders):
        for j in range(files):
            p = base / f"Pack {i}" / f"s{j}.wav"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"RIFF0000WAVE")   # not real audio; probing just fails
    return base


def markers(base: Path, phase: int):
    return list(base.rglob(f".s4_phase{phase}"))


def test_listing_stops_immediately(tmp_path):
    make_tree(tmp_path)
    stop = threading.Event()
    stop.set()
    assert list(core.iter_files(tmp_path, stop_event=stop)) == []


def test_stop_before_scan_writes_no_markers(tmp_path):
    make_tree(tmp_path)
    stop = threading.Event()
    stop.set()
    for scan, phase in [(core.scan_phase_4, 4), (core.scan_phase_5, 5)]:
        assert scan(tmp_path, ProbeCache(tmp_path), only_new=True, stop_event=stop) == []
        assert markers(tmp_path, phase) == []


def test_stop_midway_writes_no_markers(tmp_path):
    make_tree(tmp_path, folders=10)
    stop = threading.Event()
    seen = []

    def file_cb(_):
        seen.append(1)
        if len(seen) == 2:
            stop.set()      # user presses Stop while files are being probed

    core.scan_phase_4(tmp_path, ProbeCache(tmp_path), only_new=True,
                      file_cb=file_cb, stop_event=stop)
    assert markers(tmp_path, 4) == []
    assert len(seen) < 10   # queued probes were cancelled, not all 30 files probed


def test_completed_scan_still_marks_clean_folders(tmp_path):
    make_tree(tmp_path)
    core.scan_phase_4(tmp_path, ProbeCache(tmp_path), only_new=True)
    assert len(markers(tmp_path, 4)) == 5
