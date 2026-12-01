"""Silence Remover: likely loops are flagged and left unticked."""
from pathlib import Path

import pytest

from s4converter import core


@pytest.mark.parametrize("rel, expected", [
    ("Drums/Offbeat Hat 124bpm.wav", "124 BPM in name"),
    ("Drums/124 BPM offbeat hat.wav", "124 BPM in name"),
    ("Drums/hat_loop_03.wav", "'loop' in name"),
    ("Hat Loops/hat 03.wav", "in 'Hat Loops' folder"),
    ("One Shots/Kick 01.wav", ""),
    ("One Shots/Kick 909.wav", ""),          # 909 isn't a BPM
])
def test_loop_hint(tmp_path, rel, expected):
    assert core.loop_hint(tmp_path / rel, tmp_path) == expected


def test_loop_hint_ignores_folders_above_the_drive(tmp_path):
    base = tmp_path / "Loop Library USB"
    assert core.loop_hint(base / "Kicks/kick.wav", base) == ""
