"""Internal sync tracker for S-4 Sample Converter.

Replaces CCC for keeping the USB sample library current with Mac source folders.

The tracker records source-file identity (pair_label + rel_path + mtime + size).
When a source file hasn't changed, its USB counterpart is skipped on the next
sync — even if the app converted or renamed the USB copy.  Only genuinely new
or changed source files are copied over.

Sync DB is stored at the project root (.s4_sync.json) so it persists across
drive remounts without relying on either drive being mounted.

Move detection: files that disappear from one source location and reappear at
another (same filename + size) are flagged as 'moved' rather than 'deleted'.
The default action is to duplicate the existing USB file to the new USB path
(preserving any app conversions), then ask the user whether to delete the old
USB copy.  No files are deleted from USB without explicit user confirmation.
"""

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import config
from .cache import FolderMarkers

AUDIO_EXTENSIONS = {
    ".wav", ".aiff", ".aif", ".mp3", ".flac", ".m4a", ".ogg", ".wma", ".alac",
}


# ---------------------------------------------------------------------------
# Finding dataclass
# ---------------------------------------------------------------------------

@dataclass
class SyncFinding:
    status: str          # 'new' | 'updated' | 'deleted' | 'moved'
    pair_label: str
    rel_path: str        # relative to source root; old path for 'moved'
    source_path: Path    # old (may not exist) for 'moved'
    usb_path: Path       # old USB path (may already have been converted by app)
    size: int = 0
    # Populated only for 'moved' status:
    moved_to_rel_path: Optional[str] = None
    moved_to_source_path: Optional[Path] = None   # new source path (exists)
    moved_to_usb_path: Optional[Path] = None       # where to put it on USB
    # Populated only for 'deleted' status: an identical file (same name + size)
    # that is still in source and already synced, i.e. the file was moved and
    # its new location has already been copied. The USB copy at rel_path is
    # then a leftover duplicate.
    now_at_rel_path: Optional[str] = None
    # Populated only for 'deleted' status — state of the old USB copy (usb_path):
    #   'duplicate'  same size as the already-synced copy at the new location
    #   'differs'    new-location copy exists but size differs (old copy was
    #                probably processed by this app; the new copy is raw)
    #   'only_copy'  exists, and no copy at a new location — the only one on USB
    #   'missing'    no file at usb_path (already removed or renamed on USB)
    old_usb_state: Optional[str] = None
    selected: bool = field(default=True, init=False)

    def __post_init__(self) -> None:
        # Deletions start unchecked — require explicit confirmation
        if self.status == "deleted":
            self.selected = False


OLD_USB_STATE_TEXT = {
    "duplicate": "Old USB copy is an identical duplicate of the new copy — safe to delete",
    "differs":   "Old USB copy differs from the new copy (probably processed by this app; the new copy is unprocessed)",
    "only_copy": "Only copy on USB — source deleted and not found elsewhere",
    "missing":   "Old USB copy not found (already removed or renamed) — deleting only clears the tracker entry",
}


def write_deleted_report(findings: List["SyncFinding"],
                         out_dir: Optional[Path] = None) -> Optional[Path]:
    """Write a Markdown report listing 'deleted' findings (source gone, USB copy kept).

    Returns the report path, or None if there are no deleted findings.
    """
    deleted = [f for f in findings if f.status == "deleted"]
    if not deleted:
        return None
    out_dir = out_dir or config.SYNC_REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    path = out_dir / f"deleted_sources_{now:%Y%m%d_%H%M%S}.md"

    by_pair: Dict[str, List[SyncFinding]] = {}
    for f in deleted:
        by_pair.setdefault(f.pair_label, []).append(f)

    lines = [
        "# Deleted-source files",
        "",
        f"Generated {now:%Y-%m-%d %H:%M:%S}. {len(deleted)} file(s) were synced "
        "before but no longer exist in the Mac source. They were **not** deleted "
        "from the USB. Review them in the Sync tab and check the ones to remove.",
        "",
    ]
    for label in sorted(by_pair):
        items = sorted(by_pair[label], key=lambda f: f.rel_path.lower())
        lines += [f"## {label} ({len(items)})", ""]
        cur_folder = None
        for f in items:
            folder = str(Path(f.rel_path).parent)
            if folder != cur_folder:
                cur_folder = folder
                lines += ["", f"### {folder if folder != '.' else '(root)'}", ""]
            pair = pair_by_label(f.pair_label)
            lines.append(f"- **{Path(f.rel_path).name}** — {OLD_USB_STATE_TEXT.get(f.old_usb_state or '', '')}")
            lines.append(f"  - Old source: `{f.source_path}`")
            lines.append(f"  - Old USB copy: `{f.usb_path}`")
            if f.now_at_rel_path and pair:
                lines.append(f"  - Moved to (source): `{pair['source'] / f.now_at_rel_path}`")
                lines.append(f"  - New USB copy: `{pair['usb'] / f.now_at_rel_path}`")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Sync tracker
# ---------------------------------------------------------------------------

class SyncTracker:
    """Tracks which source files have been copied to USB.

    Key format: "{pair_label}|{rel_path}" → {mtime, size, synced_at}
    Uses ±2 s mtime tolerance to survive FAT32 filesystem rounding.
    """

    def __init__(self) -> None:
        self._data: Dict[str, dict] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        if config.SYNC_DB_PATH.exists():
            try:
                with open(config.SYNC_DB_PATH, "r", encoding="utf-8") as f:
                    self._data = json.load(f)
            except Exception:
                self._data = {}

    def save(self) -> None:
        if not self._dirty:
            return
        tmp = config.SYNC_DB_PATH.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, ensure_ascii=True)
            tmp.replace(config.SYNC_DB_PATH)
            self._dirty = False
        except OSError:
            pass

    def _key(self, pair_label: str, rel_path: str) -> str:
        return f"{pair_label}|{rel_path}"

    def is_synced(self, pair_label: str, rel_path: str, mtime: float, size: int) -> bool:
        """True if source file is unchanged since last sync."""
        entry = self._data.get(self._key(pair_label, rel_path))
        if not entry:
            return False
        return (
            abs(entry.get("mtime", 0) - mtime) <= config.FAT32_MTIME_TOLERANCE
            and entry.get("size", -1) == size
        )

    def mark_synced(self, pair_label: str, rel_path: str, mtime: float, size: int) -> None:
        self._data[self._key(pair_label, rel_path)] = {
            "mtime": mtime,
            "size": size,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }
        self._dirty = True

    def bootstrap(
        self, pair_label: str, rel_path: str, mtime: float, size: int, synced_at: str
    ) -> None:
        """Register a file as already synced without copying it (CCC handoff)."""
        self._data[self._key(pair_label, rel_path)] = {
            "mtime": mtime,
            "size": size,
            "synced_at": synced_at,
        }
        self._dirty = True

    def all_rel_paths_for_pair(self, pair_label: str) -> Dict[str, dict]:
        prefix = f"{pair_label}|"
        return {k[len(prefix):]: v for k, v in self._data.items() if k.startswith(prefix)}

    def remove(self, pair_label: str, rel_path: str) -> None:
        key = self._key(pair_label, rel_path)
        if key in self._data:
            del self._data[key]
            self._dirty = True

    def count_for_pair(self, pair_label: str) -> int:
        prefix = f"{pair_label}|"
        return sum(1 for k in self._data if k.startswith(prefix))

    def last_sync_time(self, pair_label: str) -> Optional[str]:
        times = [
            v["synced_at"]
            for k, v in self._data.items()
            if k.startswith(f"{pair_label}|") and "synced_at" in v
        ]
        return max(times) if times else None


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------

def _walk_source(source: Path, stop_event=None) -> Dict[str, Tuple[float, int]]:
    """Return {rel_path: (mtime, size)} for all audio files under source."""
    result: Dict[str, Tuple[float, int]] = {}
    try:
        for p in source.rglob("*"):
            if stop_event and stop_event.is_set():
                return result
            if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS:
                try:
                    st = p.stat()
                    result[str(p.relative_to(source))] = (st.st_mtime, st.st_size)
                except OSError:
                    pass
    except OSError:
        pass
    return result


def _pick_best_match(old_rel: str, candidates: List[str]) -> Optional[str]:
    """Pick the candidate path that best matches old_rel.

    One candidate → it. Several → the one sharing the most trailing path
    components with old_rel (e.g. old 'A/Pads/x.wav' prefers 'B/Pads/x.wav'
    over 'B/Rhythmic/x.wav'). A tie → None (genuinely ambiguous).
    """
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        return None
    old_parts = Path(old_rel).parts[::-1]

    def score(rel: str) -> int:
        n = 0
        for a, b in zip(old_parts, Path(rel).parts[::-1]):
            if a.lower() != b.lower():
                break
            n += 1
        return n

    scored = sorted(((score(c), c) for c in candidates), reverse=True)
    if scored[0][0] > scored[1][0]:
        return scored[0][1]
    return None


def _detect_moves(
    new_findings: List[SyncFinding],
    deleted_findings: List[SyncFinding],
    pair_usb: Path,
) -> Tuple[List[SyncFinding], List[SyncFinding], List[SyncFinding]]:
    """Cross-reference new vs deleted findings to identify moved files.

    Match heuristic: same filename (stem + ext) and same file size.
    Returns (kept_new, kept_deleted, moved).
    Several candidates → _pick_best_match (most shared trailing folders);
    a true tie is left as new + deleted.
    """
    # Index new findings by (lowered filename, size) → list of findings
    new_by_key: Dict[Tuple[str, int], List[SyncFinding]] = {}
    for f in new_findings:
        key = (Path(f.rel_path).name.lower(), f.size)
        new_by_key.setdefault(key, []).append(f)

    moved: List[SyncFinding] = []
    absorbed_new: set = set()
    kept_deleted: List[SyncFinding] = []

    for d in deleted_findings:
        key = (Path(d.rel_path).name.lower(), d.size)
        candidates = new_by_key.get(key, [])
        # Only treat as "moved" when there is exactly one unambiguous new match
        unabsorbed = [c for c in candidates if id(c) not in absorbed_new]
        best = _pick_best_match(d.rel_path, [c.rel_path for c in unabsorbed])
        if best is not None:
            n = next(c for c in unabsorbed if c.rel_path == best)
            absorbed_new.add(id(n))
            moved.append(SyncFinding(
                status="moved",
                pair_label=d.pair_label,
                rel_path=d.rel_path,           # old location
                source_path=d.source_path,     # old source (gone)
                usb_path=d.usb_path,           # old USB file (may be converted)
                size=d.size,
                moved_to_rel_path=n.rel_path,
                moved_to_source_path=n.source_path,
                moved_to_usb_path=pair_usb / n.rel_path,
            ))
        else:
            kept_deleted.append(d)

    kept_new = [f for f in new_findings if id(f) not in absorbed_new]
    return kept_new, kept_deleted, moved


def _find_current_locations(
    deleted_findings: List[SyncFinding],
    source_files: Dict[str, Tuple[float, int]],
) -> None:
    """For deleted findings, set now_at_rel_path to the source file with the same
    (filename, size) — i.e. the file was moved and already re-synced. Ties between
    several candidates are broken by _pick_best_match."""
    if not deleted_findings:
        return
    by_key: Dict[Tuple[str, int], List[str]] = {}
    for rel, (_mtime, size) in source_files.items():
        by_key.setdefault((Path(rel).name.lower(), size), []).append(rel)
    for d in deleted_findings:
        matches = by_key.get((Path(d.rel_path).name.lower(), d.size), [])
        d.now_at_rel_path = _pick_best_match(d.rel_path, matches)


def _classify_old_usb(deleted_findings: List[SyncFinding], pair_usb: Path) -> None:
    """Set old_usb_state on each deleted finding (see SyncFinding)."""
    for d in deleted_findings:
        try:
            old_size = d.usb_path.stat().st_size
        except OSError:
            d.old_usb_state = "missing"
            continue
        new_usb = pair_usb / d.now_at_rel_path if d.now_at_rel_path else None
        try:
            new_size = new_usb.stat().st_size if new_usb else None
        except OSError:
            new_size = None
        if new_size is None:
            d.old_usb_state = "only_copy"
        elif new_size == old_size:
            d.old_usb_state = "duplicate"
        else:
            d.old_usb_state = "differs"


def pair_by_label(label: str) -> Optional[dict]:
    return next((p for p in config.SYNC_PAIRS if p["label"] == label), None)


def scan_all(
    tracker: SyncTracker,
    progress_cb: Optional[Callable] = None,
    file_cb: Optional[Callable] = None,
    stop_event=None,
) -> List[SyncFinding]:
    """Scan all configured sync pairs; return files that need attention."""
    all_findings: List[SyncFinding] = []

    # Walk all pairs first so progress is reported across the full library,
    # not reset to 0% at the start of each pair.
    pair_data = []
    for pair in config.SYNC_PAIRS:
        if stop_event and stop_event.is_set():
            break
        if not pair["source"].exists():
            continue
        source_files = _walk_source(pair["source"], stop_event)
        pair_data.append((pair, source_files))

    grand_total = sum(len(sf) for _, sf in pair_data)
    done = 0

    for pair, source_files in pair_data:
        if stop_event and stop_event.is_set():
            break
        label = pair["label"]
        source: Path = pair["source"]
        usb: Path = pair["usb"]

        new_or_updated: List[SyncFinding] = []
        deleted: List[SyncFinding] = []

        for rel, (mtime, size) in sorted(source_files.items()):
            if stop_event and stop_event.is_set():
                return all_findings
            if file_cb:
                file_cb(str(source / rel))
            done += 1
            if progress_cb and grand_total:
                progress_cb(done, grand_total)
            if tracker.is_synced(label, rel, mtime, size):
                continue
            prev = tracker._data.get(tracker._key(label, rel))
            new_or_updated.append(SyncFinding(
                status="updated" if prev else "new",
                pair_label=label,
                rel_path=rel,
                source_path=source / rel,
                usb_path=usb / rel,
                size=size,
            ))

        # Files previously tracked but no longer in source
        # (size comes from the tracker entry — _detect_moves matches on
        # (filename, size), so a missing size would make every move undetectable)
        for rel, info in tracker.all_rel_paths_for_pair(label).items():
            if rel not in source_files:
                deleted.append(SyncFinding(
                    status="deleted",
                    pair_label=label,
                    rel_path=rel,
                    source_path=source / rel,
                    usb_path=usb / rel,
                    size=int(info.get("size", 0)),
                ))

        # Cross-reference new ↔ deleted to detect moves
        kept_new, kept_deleted, moved = _detect_moves(new_or_updated, deleted, usb)
        _find_current_locations(kept_deleted, source_files)
        _classify_old_usb(kept_deleted, usb)

        all_findings.extend(kept_new)
        all_findings.extend(moved)
        all_findings.extend(kept_deleted)

    return all_findings


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

def _invalidate_ancestors(folder: Path, pair_label: str) -> None:
    """Remove markers from folder up to and including the sync pair USB root.

    Ensures that a fast scan won't skip any intermediate folder on the path
    to a newly-copied file, even if ancestor markers were written by a prior
    all-clean scan.
    """
    pair_usb = next(
        (Path(p["usb"]) for p in config.SYNC_PAIRS if p["label"] == pair_label),
        None,
    )
    # Stop before the parent of pair_usb (i.e. the USB base dir) so we never
    # invalidate the drive root itself.
    stop_before = pair_usb.parent if pair_usb else None
    current = folder
    while current != stop_before and current != current.parent:
        FolderMarkers.invalidate(current)
        current = current.parent


def apply_copy(finding: SyncFinding, tracker: SyncTracker) -> bool:
    """Copy source → USB (new/updated) or duplicate old USB → new USB (moved).

    Returns True on success.
    """
    if finding.status == "moved":
        return _apply_moved_duplicate(finding, tracker)

    try:
        finding.usb_path.parent.mkdir(parents=True, exist_ok=True)
        # Invalidate the destination folder and all ancestor markers so the
        # next fast scan rechecks every folder on the path to this new file.
        _invalidate_ancestors(finding.usb_path.parent, finding.pair_label)
        suffix = finding.usb_path.suffix
        tmp = finding.usb_path.parent / (finding.usb_path.stem + ".__synctmp__" + suffix)
        shutil.copy2(finding.source_path, tmp)
        tmp.replace(finding.usb_path)
        st = finding.source_path.stat()
        tracker.mark_synced(finding.pair_label, finding.rel_path, st.st_mtime, st.st_size)
        return True
    except (OSError, shutil.Error):
        try:
            tmp.unlink(missing_ok=True)  # type: ignore[possibly-undefined]
        except Exception:
            pass
        return False


def _apply_moved_duplicate(finding: SyncFinding, tracker: SyncTracker) -> bool:
    """Duplicate: copy the old USB file to the new USB path, update tracker.

    If the old USB file no longer exists (already deleted manually), falls back
    to copying the new source file instead.  Either way the old tracker entry
    is replaced with the new location.
    """
    if not finding.moved_to_usb_path or not finding.moved_to_rel_path:
        return False

    dst = finding.moved_to_usb_path
    src = finding.usb_path if finding.usb_path.exists() else finding.moved_to_source_path

    if src is None or not src.exists():
        return False

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        _invalidate_ancestors(dst.parent, finding.pair_label)
        tmp = dst.parent / (dst.stem + ".__synctmp__" + dst.suffix)
        shutil.copy2(src, tmp)
        tmp.replace(dst)
        # Update tracker: remove old entry, record new location
        tracker.remove(finding.pair_label, finding.rel_path)
        if finding.moved_to_source_path and finding.moved_to_source_path.exists():
            st = finding.moved_to_source_path.stat()
            tracker.mark_synced(
                finding.pair_label, finding.moved_to_rel_path, st.st_mtime, st.st_size
            )
        return True
    except (OSError, shutil.Error):
        try:
            tmp.unlink(missing_ok=True)  # type: ignore[possibly-undefined]
        except Exception:
            pass
        return False


def apply_delete_usb(finding: SyncFinding, tracker: SyncTracker) -> bool:
    """Remove a USB file whose source was deleted, and remove from tracker.

    Only called when the user explicitly selects a 'deleted' finding for removal.
    Also removes the macOS AppleDouble sidecar (._name) and any folders left
    empty (only hidden files such as .DS_Store / .s4_phase* markers), up to the
    pair's USB root.
    """
    try:
        if finding.usb_path.exists():
            finding.usb_path.unlink()
        sidecar = finding.usb_path.with_name("._" + finding.usb_path.name)
        if sidecar.exists():
            sidecar.unlink()
        tracker.remove(finding.pair_label, finding.rel_path)
    except OSError:
        return False
    pair = pair_by_label(finding.pair_label)
    if pair:
        _prune_empty_dirs(finding.usb_path.parent, pair["usb"])
    return True


def _prune_empty_dirs(folder: Path, root: Path) -> None:
    """Remove folder and its ancestors (below root) while they hold only hidden files."""
    root = Path(root)
    folder = Path(folder)
    while folder != root and root in folder.parents:
        try:
            entries = list(folder.iterdir())
            if any(not e.name.startswith(".") or e.is_dir() for e in entries):
                return
            for e in entries:
                e.unlink()
            folder.rmdir()
            sidecar = folder.parent / ("._" + folder.name)  # AppleDouble for the folder
            if sidecar.is_file():
                sidecar.unlink()
        except OSError:
            return
        folder = folder.parent


# ---------------------------------------------------------------------------
# Bootstrap (CCC handoff)
# ---------------------------------------------------------------------------

def _build_usb_stem_index(usb: Path) -> Dict[str, set]:
    """Build {usb_folder_str: {lowercase_stem, ...}} for quick USB presence checks.

    Used by bootstrap to detect files that are already on USB, even if the app
    converted their format (e.g. Kick.aiff on source → Kick.wav on USB).
    """
    index: Dict[str, set] = {}
    try:
        for p in usb.rglob("*"):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS:
                key = str(p.parent)
                index.setdefault(key, set()).add(p.stem.lower())
    except OSError:
        pass
    return index


def bootstrap_all(
    tracker: SyncTracker,
    synced_at: str,
    progress_cb: Optional[Callable] = None,
    file_cb: Optional[Callable] = None,
    stop_event=None,
) -> Tuple[int, int]:
    """Register source files that are already present on USB as synced.

    Ground-truth approach: checks what is actually on USB rather than
    relying on file timestamps (audio samples have old mtimes from the
    producer, not from when you added them to the Mac folder).

    A source file is considered 'already synced' if a file with the same
    stem exists on USB at the corresponding path — handles the case where
    the app already converted the format (e.g. .aiff → .wav).

    Files with no USB counterpart are left unregistered and appear as NEW
    on the next scan.

    Returns (registered, skipped_new) counts.
    """
    registered = skipped_new = 0
    for pair in config.SYNC_PAIRS:
        if stop_event and stop_event.is_set():
            break
        label = pair["label"]
        source: Path = pair["source"]
        usb: Path = pair["usb"]

        if not source.exists():
            continue

        if file_cb:
            file_cb(str(source))

        # Build a stem index of what's already on USB for this pair
        usb_index = _build_usb_stem_index(usb) if usb.exists() else {}

        source_files = _walk_source(source, stop_event)
        n = len(source_files)

        for i, (rel, (mtime, size)) in enumerate(sorted(source_files.items())):
            if stop_event and stop_event.is_set():
                break
            if file_cb:
                file_cb(str(source / rel))
            if progress_cb and n:
                progress_cb(i + 1, n)

            # Check if a file with the same stem exists on USB
            usb_file = usb / rel
            usb_folder_key = str(usb_file.parent)
            usb_stems = usb_index.get(usb_folder_key, set())
            on_usb = usb_file.stem.lower() in usb_stems

            if on_usb:
                tracker.bootstrap(label, rel, mtime, size, synced_at)
                registered += 1
            else:
                skipped_new += 1  # not on USB — will appear as NEW

    return registered, skipped_new
