"""Sync engine: move detection, old-USB-copy classification, delete cleanup, report."""
from s4converter import sync
from tests.conftest import move, sync_everything, write


def by_path(findings):
    return {f.rel_path: f for f in findings}


def test_fresh_move_is_detected_as_moved(pair):
    src, usb = pair
    write(src / "Old/a.wav", 100)
    tr = sync.SyncTracker()
    sync_everything(tr)
    move(src, "Old/a.wav", "New/a.wav")

    [f] = sync.scan_all(tr)
    assert f.status == "moved"
    assert f.moved_to_rel_path == "New/a.wav"
    assert f.size == 100

    assert sync.apply_copy(f, tr)
    assert (usb / "New/a.wav").exists()
    assert sync.scan_all(tr) == []


def test_deleted_finding_carries_tracker_size(pair):
    src, _ = pair
    write(src / "gone.wav", 50)
    tr = sync.SyncTracker()
    sync_everything(tr)
    (src / "gone.wav").unlink()

    [f] = sync.scan_all(tr)
    assert (f.status, f.size, f.now_at_rel_path) == ("deleted", 50, None)


def test_same_name_and_size_tie_broken_by_folder(pair):
    src, _ = pair
    for sub in ("Pads", "Rhythmic"):
        write(src / f"Old/{sub}/x.wav", 300)
    tr = sync.SyncTracker()
    sync_everything(tr)
    move(src, "Old/Pads", "New/Pads")
    move(src, "Old/Rhythmic", "New/Rhythmic")

    f = by_path(sync.scan_all(tr))
    assert f["Old/Pads/x.wav"].moved_to_rel_path == "New/Pads/x.wav"
    assert f["Old/Rhythmic/x.wav"].moved_to_rel_path == "New/Rhythmic/x.wav"


def test_true_tie_is_left_unpaired(pair):
    src, _ = pair
    write(src / "Old/A/y.wav", 300)
    write(src / "Old/B/y.wav", 300)
    tr = sync.SyncTracker()
    sync_everything(tr)
    move(src, "Old/A/y.wav", "New/C/y.wav")
    move(src, "Old/B/y.wav", "New/D/y.wav")

    statuses = sorted(f.status for f in sync.scan_all(tr))
    assert statuses == ["deleted", "deleted", "new", "new"]


def _already_resynced_move(src, usb, tr, name, size):
    """Simulate the pre-fix aftermath: moved on Mac, new location copied as NEW."""
    move(src, f"Old/{name}", f"New/{name}")
    new = sync.SyncFinding("new", "P", f"New/{name}", src / "New" / name,
                           usb / "New" / name, size=size)
    assert sync.apply_copy(new, tr)


def test_old_usb_state_classification(pair):
    src, usb = pair
    for name, size in [("dup.wav", 100), ("proc.wav", 200), ("only.wav", 300), ("miss.wav", 400)]:
        write(src / "Old" / name, size)
    tr = sync.SyncTracker()
    sync_everything(tr)
    _already_resynced_move(src, usb, tr, "dup.wav", 100)
    _already_resynced_move(src, usb, tr, "proc.wav", 200)
    write(usb / "Old/proc.wav", 150)                       # processed on USB
    (src / "Old/only.wav").unlink()
    (src / "Old/miss.wav").unlink()
    (usb / "Old/miss.wav").unlink()

    f = by_path(sync.scan_all(tr))
    assert {k: v.old_usb_state for k, v in f.items()} == {
        "Old/dup.wav": "duplicate", "Old/proc.wav": "differs",
        "Old/only.wav": "only_copy", "Old/miss.wav": "missing",
    }
    assert f["Old/dup.wav"].now_at_rel_path == "New/dup.wav"
    assert f["Old/only.wav"].now_at_rel_path is None


def test_delete_removes_sidecars_and_empty_folders_only(pair):
    src, usb = pair
    write(src / "Old/Pack/a.wav", 10)
    write(src / "Keep/k.wav", 10)
    tr = sync.SyncTracker()
    sync_everything(tr)
    for junk in ("Old/Pack/._a.wav", "Old/Pack/.DS_Store", "Old/._Pack", "._Old"):
        write(usb / junk, 1)
    (src / "Old/Pack/a.wav").unlink()

    [f] = sync.scan_all(tr)
    assert sync.apply_delete_usb(f, tr)
    remaining = sorted(str(p.relative_to(usb)) for p in usb.rglob("*"))
    assert remaining == ["Keep", "Keep/k.wav"]
    assert sync.scan_all(tr) == []


def test_delete_keeps_folder_with_other_visible_files(pair):
    src, usb = pair
    write(src / "Old/a.wav", 10)
    write(src / "Old/b.wav", 10)
    tr = sync.SyncTracker()
    sync_everything(tr)
    (src / "Old/a.wav").unlink()

    [f] = sync.scan_all(tr)
    assert sync.apply_delete_usb(f, tr)
    assert (usb / "Old/b.wav").exists()


def test_deleted_report_lists_full_paths_and_state(pair):
    src, usb = pair
    write(src / "Old/dup.wav", 100)
    tr = sync.SyncTracker()
    sync_everything(tr)
    _already_resynced_move(src, usb, tr, "dup.wav", 100)

    text = sync.write_deleted_report(sync.scan_all(tr)).read_text()
    assert str(usb / "Old/dup.wav") in text
    assert str(src / "New/dup.wav") in text
    assert sync.OLD_USB_STATE_TEXT["duplicate"] in text


def test_no_report_without_deleted(pair):
    assert sync.write_deleted_report([]) is None
