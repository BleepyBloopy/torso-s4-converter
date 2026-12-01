"""Sync tab, driven offscreen: table contents, Copy/Delete buttons, Sync + Convert dialog."""
from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtWidgets import QMessageBox

import pytest

from s4converter import sync
from tests.conftest import sync_everything, write


@pytest.fixture
def win(qapp, pair):
    from s4converter import gui
    w = gui.MainWindow()
    w.sync_tracker = sync.SyncTracker()
    yield w
    w.close()


def sync_tab(win):
    from s4converter import gui
    return next(win.tabs.widget(i) for i in range(win.tabs.count())
                if isinstance(win.tabs.widget(i), gui.SyncTab))


def load(tab, findings):
    tab.findings = findings
    tab.table.set_findings(findings, tab._row_builder)
    tab._color_status_cells()


class Dialogs:
    """Answers the next modal QMessageBoxes in order; records their text."""

    def __init__(self, qapp):
        self.qapp, self.texts, self.answers = qapp, [], []

    def answer(self, *buttons):
        self.answers.extend(buttons)
        QTimer.singleShot(20, self._poke)

    def _poke(self):
        box = self.qapp.activeModalWidget()
        if isinstance(box, QMessageBox) and self.answers:
            self.texts.append(box.text())
            b = self.answers.pop(0)
            (b if not isinstance(b, QMessageBox.StandardButton) else box.button(b)).click()
        if self.answers:
            QTimer.singleShot(20, self._poke)


def wait_until(cond, ms=10000):
    loop, t = QEventLoop(), QTimer()
    t.timeout.connect(lambda: cond() and loop.quit())
    t.start(20)
    QTimer.singleShot(ms, loop.quit)
    loop.exec()
    t.stop()
    assert cond(), "timed out"


@pytest.fixture
def deleted_setup(pair):
    src, usb = pair
    write(src / "Old/a.wav", 10)
    write(src / "Keep/k.wav", 10)
    tr = sync.SyncTracker()
    sync_everything(tr)
    (src / "Old/a.wav").unlink()
    return src, usb


def test_table_shows_full_paths_and_note(deleted_setup, win):
    src, usb = deleted_setup
    tab = sync_tab(win)
    load(tab, sync.scan_all(win.sync_tracker))
    t = tab.table
    headers = [t.horizontalHeaderItem(c).text() for c in range(1, t.columnCount())]
    assert headers == ["Pair", "Status", "Size", "Source Path", "USB Path",
                       "Moved To (Source)", "Note"]
    row = [t.item(0, c).text() for c in range(1, t.columnCount())]
    assert row[3] == str(src / "Old/a.wav") and row[4] == str(usb / "Old/a.wav")
    assert row[6] == sync.OLD_USB_STATE_TEXT["only_copy"]
    assert not t.wordWrap()
    assert tab.delete_btn.isEnabled()


def test_copy_selected_never_deletes(qapp, deleted_setup, win):
    _, usb = deleted_setup
    tab = sync_tab(win)
    load(tab, sync.scan_all(win.sync_tracker))
    tab.table.select_all(True)
    d = Dialogs(qapp)
    d.answer(QMessageBox.StandardButton.Ok)
    tab.start_copy()
    assert "Only DELETED rows" in d.texts[0]
    assert (usb / "Old/a.wav").exists()


def test_delete_old_copies_no_then_yes(qapp, deleted_setup, win):
    _, usb = deleted_setup
    tab = sync_tab(win)
    load(tab, sync.scan_all(win.sync_tracker))
    tab.table.select_all(True)
    d = Dialogs(qapp)

    d.answer(QMessageBox.StandardButton.No)
    tab.start_delete_old()
    assert "ONLY copy on USB" in d.texts[0]
    assert (usb / "Old/a.wav").exists()

    d.answer(QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.Ok)
    tab.start_delete_old()
    wait_until(lambda: len(d.texts) == 3)
    assert not (usb / "Old").exists()
    assert (usb / "Keep/k.wav").exists()
    assert tab.table.rowCount() == 0 and not tab.delete_btn.isEnabled()


def test_sync_convert_dialog_offers_deleted_list(qapp, deleted_setup, win, monkeypatch):
    from s4converter import gui
    tab = sync_tab(win)
    findings = sync.scan_all(win.sync_tracker)
    monkeypatch.setattr(tab, "_start_scan_worker", lambda on_done, label: on_done(findings))
    opened, copied = [], []
    monkeypatch.setattr(gui.subprocess, "run", lambda cmd, **kw: opened.append(cmd))
    monkeypatch.setattr(tab, "_run_copy_worker", lambda *a, **k: copied.append(1))

    d = Dialogs(qapp)
    def click_view():
        box = qapp.activeModalWidget()
        d.texts.append(box.text())
        next(b for b in box.buttons() if b.text() == "View Deleted List").click()
        d.answer(QMessageBox.StandardButton.No)
    QTimer.singleShot(20, click_view)
    tab.start_sync_and_convert()

    assert len(d.texts) == 2                      # dialog re-shown after viewing
    assert opened and opened[0][-1].endswith(".md")
    assert not copied                             # answered No


def test_every_sync_button_has_a_tooltip(win):
    tab = sync_tab(win)
    for b in (tab.sync_convert_btn, tab.scan_btn, tab.apply_btn, tab.delete_btn,
              tab.configure_btn, tab.bootstrap_btn):
        assert len(b.toolTip()) > 20, b.text()


def test_drive_light(win, tmp_path):
    win.path_edit.setText(str(tmp_path))
    assert "Drive connected" == win.drive_light.toolTip()
    win.path_edit.setText(str(tmp_path / "nope"))
    assert "Drive not found" == win.drive_light.toolTip()
