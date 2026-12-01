"""Tabs 2–7 and shared UI: guided 1 → 2 flow, empty-state text, locked-tab hints."""
import pytest

from s4converter import gui


@pytest.fixture
def win(qapp, pair):
    w = gui.MainWindow()
    yield w
    w.close()


def phase_tabs(win):
    return [win.tabs.widget(i) for i in range(win.tabs.count())
            if isinstance(win.tabs.widget(i), gui.PhaseTab)]


EXPECTED_VERBS = {
    "Wav Format": "2. Convert Selected",
    "Silence Remover": "2. Trim Selected",
    "File Cleanup": "2. Clean Up Selected",
    "Name Cleanup": "2. Rename Selected",
    "Fake Stereo to Mono": "2. Convert to Mono",
    "BPM Detection": "2. Add BPM to Names",
}


def test_every_phase_tab_has_numbered_flow_with_a_verb(win):
    tabs = {t.title: t for t in phase_tabs(win)}
    assert set(tabs) == set(EXPECTED_VERBS)
    for title, verb in EXPECTED_VERBS.items():
        t = tabs[title]
        assert t.scan_btn.text() == "1. Scan"
        assert t.apply_btn.text() == verb
        assert t.finds in t.scan_btn.toolTip()
        assert t.apply_btn.toolTip()


def test_phase_tab_empty_state_guides_then_confirms(win):
    t = phase_tabs(win)[0]
    assert t.table.placeholder.startswith("Click  1. Scan")
    t.findings = []
    t.table.set_findings([], t.row_builder)
    # a scan with no results says so instead of a blank table
    from unittest import mock
    with mock.patch.object(gui.QMessageBox, "information"):
        t.on_scan_done([])
    assert t.table.placeholder.startswith("✓ All clean")


def test_locked_tabs_explain_why(win):
    for i in range(1, win.tabs.count()):
        assert not win.tabs.isTabEnabled(i)
        assert "Load" in win.tabs.tabToolTip(i)


def test_primary_buttons_have_a_disabled_look(win):
    for t in phase_tabs(win):
        assert ":disabled" in t.apply_btn.styleSheet()


def test_sync_placeholder_tells_you_to_load_first(win):
    from tests.test_gui_sync import sync_tab
    tab = sync_tab(win)
    assert "Load the drive first" in tab.table.placeholder


def test_path_column_takes_spare_width(win):
    t = next(t for t in phase_tabs(win) if t.title == "Wav Format")
    from PyQt6.QtWidgets import QHeaderView
    col = t.table.columns.index("Path")
    assert t.table.horizontalHeader().sectionResizeMode(col) == QHeaderView.ResizeMode.Stretch


def test_tabs_ordered_routine_first(win):
    titles = [win.tabs.tabText(i) for i in range(win.tabs.count())]
    assert titles == ["1. Sync", "2. Wav Format", "3. Name Cleanup", "4. Silence Remover",
                      "5. File Cleanup", "6. Fake Stereo to Mono", "7. BPM Detection"]


def test_stopped_scan_says_stopped_not_scanning(win):
    t = phase_tabs(win)[0]
    t.count_label.setText("Scanning…")
    t.on_scan_stopped()
    assert t.count_label.text() == "Stopped"
    assert not t.apply_btn.isEnabled()
    assert t.table.placeholder.startswith("Scan stopped")
