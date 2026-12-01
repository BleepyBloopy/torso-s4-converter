"""Shared fixtures. Every test runs against a throwaway source/USB tree and
tracker DB — the real .s4_sync.json, config.json pairs and USB are never touched."""
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from s4converter import config, sync


@pytest.fixture
def pair(tmp_path, monkeypatch):
    """One sync pair 'P' with empty src/ and usb/ dirs; config isolated."""
    src, usb = tmp_path / "src", tmp_path / "usb"
    src.mkdir()
    usb.mkdir()
    monkeypatch.setattr(config, "SYNC_DB_PATH", tmp_path / "sync.json")
    monkeypatch.setattr(config, "SYNC_REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "SYNC_PAIRS", [{"label": "P", "source": src, "usb": usb}])
    return src, usb


def write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def sync_everything(tracker: "sync.SyncTracker") -> None:
    for f in sync.scan_all(tracker):
        assert sync.apply_copy(f, tracker)
    tracker.save()


def move(src: Path, old: str, new: str) -> None:
    os.renames(src / old, src / new)


@pytest.fixture(scope="session")
def qapp():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])
