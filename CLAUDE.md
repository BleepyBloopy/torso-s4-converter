# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

A Python tool to standardize and organize audio sample libraries for the **Torso S-4** hardware sampler. Target format is always **48 kHz, 16-bit WAV**. Operates in-place on an external USB drive; the Mac source folder is never modified.

## Commands

```bash
# First-time setup (installs ffmpeg, uv, venv, and all Python deps) — macOS
./setup.sh

# Launch (macOS: double-click launch-s4converter-MacOS.command, or from terminal:)
uv run python -m s4converter.gui
# The .command file auto-closes its Terminal window via osascript when the app exits.

# Run CLI (all phases, interactive)
uv run python -m s4converter.cli --path /Volumes/S-4/SAMPLES

# Common CLI flags
uv run python -m s4converter.cli --quick          # Phase 1 only, no prompts
uv run python -m s4converter.cli --dry-run        # Preview only, no changes
uv run python -m s4converter.cli --phases 1,4     # Run specific phases only
uv run python -m s4converter.cli --full-scan      # Ignore folder markers, re-scan everything
uv run python -m s4converter.cli --report         # Export CSV + Markdown library report

# Tests (offscreen Qt; never touches the real tracker, config pairs or USB)
uv pip install -r requirements-dev.txt
uv run python -m pytest -q
```

Tests live in `tests/` — `test_sync.py` (sync engine) `test_gui_tabs.py` (tabs 2–7: numbered flow, verbs, empty-state text, locked-tab tooltips), and `test_gui_sync.py` (Sync tab driven offscreen: `QT_QPA_PLATFORM=offscreen`, modal dialogs answered via the `Dialogs` helper). The `pair` fixture in `conftest.py` monkeypatches `config.SYNC_DB_PATH` / `SYNC_PAIRS` / `SYNC_REPORTS_DIR` to a tmp dir. GitHub Actions (`.github/workflows/tests.yml`) runs the suite on every push/PR to `main` (macOS runner, PyQt6 + pytest only). Add a test for every behaviour change. No build step.

## Architecture

```
config.json         ← user-editable thresholds (edit this, not config.py)
.s4_sync.json       ← sync tracker DB (auto-created at project root, gitignored)
s4converter/
    config.py       ← loads config.json, exposes constants (incl. SYNC_PAIRS, SYNC_DB_PATH)
    cache.py        ← ProbeCache + FolderMarkers
    core.py         ← all scan/apply logic (UI-agnostic)
    sync.py         ← SyncTracker + Mac→USB sync logic (Tab 1, independent of core)
    cli.py          ← interactive terminal interface
    gui.py          ← PyQt6 GUI (phase tabs, inline editing)
```

**Dependency direction:** `config.py` ← `cache.py` ← `core.py` ← `cli.py` / `gui.py`. `sync.py` depends only on `config.py`. The core is fully decoupled from both UIs.

## The seven tabs

| Tab | Name | What it does |
|-----|------|-------------|
| 1 | Sync | Copies new/changed Mac source files to USB; move detection; never auto-deletes from USB |
| 2 | Wav Format | Converts non-WAV audio (incl. MP4) + wrong-SR/bit-depth WAVs → 48 kHz 16-bit WAV in one pass |
| 3 | Name Cleanup | BPM relabel (scan_bpm_relabel) + non-ASCII romanization (scan_phase_7) + long prefix/name (scan_long_prefix) combined |
| 4 | Silence Remover | Trims leading/trailing silence (scan_phase_5 / apply_phase_5); likely loops (`core.loop_hint`) start unticked |
| 5 | File Cleanup | Folder collapse (scan_phase_8) + junk file deletion (scan_junk_files) combined |
| 6 | Fake Stereo to Mono | Converts fake-stereo to mono (scan_phase_4 / apply_phase_4); has Loose mode checkbox |
| 7 | BPM Detection | BPM detection via `aubio`, renames with `{bpm}bpm_` prefix (scan_phase_6 / apply_phase_6) |

Tabs are ordered by observed usage (USB folder markers + cache, 2026-12-01): 1–3 are the routine for every new batch, 4–7 are occasional. A rich-text caption above the `QTabWidget` in `MainWindow._build_ui` says "Every run: 1. Sync → 2. Wav Format → 3. Name Cleanup · As needed: 4–7". Code never relies on tab indexes — find tabs with `isinstance` (e.g. Sync + Convert locates `Phase1Tab`). Tab 1 (Sync) is always enabled even before loading a drive. Tabs 2–7 require a drive to be loaded. Internal phase numbers (used in `Finding.phase` and core functions) are 1–10:
- Phases 2, 3, 7 → Name Cleanup tab (prefix, long name, non-ASCII)
- Phase 4 → Fake Stereo to Mono tab
- Phase 5 → Silence Remover tab
- Phase 6 → BPM Detection tab (also used by scan_bpm_relabel Finding objects)
- Phase 8 → File Cleanup tab (folder collapse)
- Phase 9 → File Cleanup tab (junk file deletion)
- Phase 10 → marker-only ID for scan_bpm_relabel (prevents interference with phase 6 markers)

## Core patterns

**scan/apply split:** Every phase has `scan_phase_N()` → `List[Finding]` and `apply_phase_N(finding)`. Scan is always read-only. GUI and CLI call them the same way.

**Guided tab UI** (`gui.py`): `PhaseTab.__init__` takes `apply_label` (verb, e.g. "Convert Selected") and `finds` (what the scan looks for). Toolbar reads `1. Scan → 2. <apply_label>`; both tooltips are built from `finds`. `FindingsTable.placeholder` / `set_placeholder()` draw centred empty-state text in `paintEvent` when there are no rows: initially "Click 1. Scan to look for {finds}", "✓ All clean" after an empty scan (`on_scan_done`), "✓ Done" after `_prune_succeeded` empties the table. `FindingsTable._stretch_col` = the "Path" column (Stretch mode) if present, else the last section stretches; `resizeColumnsToContents()` at init keeps headers readable before the first scan. Shared styles `PRIMARY_BTN_STYLE` / `DANGER_BTN_STYLE` include `:disabled` rules (a bare background-color would keep disabled buttons coloured). Locked tabs get `MainWindow._LOCKED_TAB_TIP` as tab tooltip; on Load it becomes "Finds {finds}.". SyncTab: `_refresh_placeholder(blocked_reason)` (called from `_update_scan_buttons`) shows the blocking reason, the last result (`_empty_msg`), or what to click.

**Post-apply table pruning** (`PhaseTab._prune_succeeded`): Called from both `on_apply_done` and `on_apply_stopped`. Computes `failed_ids = {id(f) for f in worker.failed_findings}` and `applied_ids = {id(f) for f in worker.findings}`, then keeps only findings that were either not applied (unchecked) or applied and failed. Rebuilds the table and updates the count label and Apply button. `_on_table_pruned()` is an empty hook; `NameCleanupTab` overrides it to refresh the Not BPM button state. `FileCleanupTab.on_apply_done` overrides the base without calling super, so it calls `_prune_succeeded()` explicitly.

**`FindingsTable` pagination:** `_PAGE_SIZE = 1000` (class constant). `_rebuild_display()` renders only the current page slice (`page_findings()`). A pagination bar (`make_pagination_bar()`) sits below the table and is hidden when all findings fit on one page. Key methods:
- `go_to_page(n)`: calls `_sync_page_to_flags()` to flush checkbox + editable-col state to finding objects before switching, then rebuilds and updates the bar.
- `select_page(checked)`: checks/unchecks only the current page; does not touch other pages' `.selected` flags.
- `select_all(checked)`: updates every finding's `.selected` flag, then reflects state in current page checkboxes.
- `get_selected_findings()`: calls `_sync_page_to_flags()` first so the current page is flushed, then returns `[f for f in self.findings if f.selected]`.
- `_edits: dict[int, str]`: caches editable-col values keyed by `id(finding)` so inline edits on page N survive navigation to page M. `get_col_value()` checks the current page's live table rows first, then falls back to `_edits`.

**`FindingsTable` multi-select:** `ExtendedSelection` mode is set explicitly. Clicking a checkbox in a multi-row selection propagates the same state to all selected rows via `_on_item_changed`. Space key toggles all highlighted rows. `_rebuilding` flag prevents `itemChanged` firing during `_rebuild_display`; `_propagating` flag prevents cascading when bulk-setting checkboxes (used in `select_all`, `keyPressEvent`, and `_on_item_changed`).

**`Finding` dataclass** (`core.py`): `phase`, `path`, `reason`, `current`, `target`, `suggested_name`, `extra` (phase-specific dict), `selected` (bool). The `extra` dict carries phase-specific data (e.g. `{"type": "non_wav"}` for phase 1, `{"classification": "dual_mono", "keep_channel": "L"}` for phase 4).

**Atomic writes:** All conversions write to `stem.__tmp__.wav` then `os.replace()` onto the target. `_cleanup_tmp()` removes the temp on failure.

**`ProbeCache`** (`cache.py`): Keyed by `"path|mtime|size"`. Stores ffprobe results in `.s4_cache.json` at the base dir. Phases 4, 5, and 6 also store their own analysis results directly in `cache._data` using prefixed keys (`"stereo|..."`, `"silence|..."`, `"bpm|..."`). `cache.save()` is always called at the end of a run. Cache I/O uses `encoding="utf-8", errors="replace"` to survive filenames with non-ASCII characters (©, é, etc.).

`ProbeCache` also stores user-reviewed BPM Relabel suppressions: `mark_bpm_relabel_reviewed(path)` writes `"bpm_relabel_skip|{path}" = True`; `is_bpm_relabel_reviewed(path)` reads it. Used by `scan_bpm_relabel` to permanently skip files the user has dismissed via the "Not BPM" button.

**Subprocess encoding:** All `subprocess.run` calls in `core.py` use `encoding="utf-8", errors="replace"` (never bare `text=True`) so that ffprobe/ffmpeg output containing non-ASCII filenames does not raise `UnicodeDecodeError`.

**`FolderMarkers`** (`cache.py`): Per-phase hidden marker files `.s4_phase{N}` in each folder. `ALL_MARKER_PHASES = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 9, 10})`. Each scan phase reads and writes only its own marker — no cross-phase interference.

- `is_folder_clean(folder, phase, exts)`: checks the phase marker, with O(1) fast path on `folder.stat().st_mtime`. Slow path (directory changed) checks both files and direct subdirectory mtimes — subdirs must be checked too because a newly synced subfolder won't change the parent's file listing but will change the parent's mtime. Phase 1 falls back to legacy `.s4_processed` for migration.
- `mark_folder(folder, phase)`: touches `.s4_phase{N}` with current timestamp (explicit `os.utime` to override FAT32 rounding).
- `invalidate(folder)`: removes all `.s4_phase{N}` files plus the legacy `.s4_processed`.

**Stopping:** `iter_files(..., stop_event=)` checks `core._stopped(stop_event)` once per folder; `parallel_ffprobe` cancels queued futures on stop. Every scan returns **before** writing folder markers when stopped (`if _stopped(stop_event): return findings`) — a stopped scan never checked all folders, so marking them would make later fast scans skip them forever. Keep this guard in any new scan. Tests: `tests/test_stop.py`. In the GUI, `PhaseTab.on_scan_stopped` shows "Stopped" + a placeholder; `_stopping` freezes progress updates and the bar goes indeterminate (`setRange(0, 0)`) while listing and while stopping.

`iter_files` passes `phase` to `is_folder_clean` and calls `dirs.clear()` to stop descent into clean subtrees. `_propagate_ancestor_markers(base_dir, seed_folders, phase)` propagates markers up the ancestor chain after an all-clean pass, so the second scan of a large drive is near-instant at the top level.

**`_invalidate_ancestors`** (`sync.py`): Called after every `apply_copy` that writes a file to USB. Walks from the file's parent directory up to the sync pair's USB root and calls `FolderMarkers.invalidate()` at each level. Ensures the next fast scan descends through newly populated directories instead of being blocked by stale ancestor markers.

**Parallelism:** `parallel_ffprobe()` uses `ThreadPoolExecutor` (default 2 workers) only for probing. All actual conversions are single-threaded and sequential.

**Phase 4 stereo classification thresholds** (all configurable via `config.json`):
- `dual_mono`: L-R diff ≤ `stereo_strict_threshold_db` (default -90 dB) — selected by default
- `one_side`: one channel > 40 dB louder — selected by default
- `near_mono`: diff between -90 and -60 dB — shown only in loose mode, unselected by default
- `true_stereo`: diff > -60 dB — never flagged

**Silence Remover loop protection** (`core.loop_hint(path, base_dir)`): returns why a file is probably a loop — a BPM 60–220 in the stem (`_LOOP_BPM_RE`, e.g. `124bpm`, `124 BPM`), `loop` in the stem, or `loop` in a folder name between the file and `base_dir` (folders above the drive are ignored) — or `""`. `scan_phase_5` sets `selected=not hint` and `extra["loop_hint"]`; `SilenceTab` shows it in a last column "Likely loop? (left unticked)", and the tab description warns that offbeat loops start with silence on purpose and trimming either end changes the loop length. Tests: `tests/test_silence.py`.

**`scan_bpm_relabel`** (`core.py`): Finds WAV files with a bare 2–3 digit number in the stem (BPM range 60–220) not followed by `bpm`. Runs in the Name Cleanup tab (before non-ASCII and long prefix passes). Accepts `cache: Optional[ProbeCache]` to skip files marked as reviewed. False-positive filters (applied in order):
- `is_bpm_relabel_reviewed(path)` — user-reviewed via "Not BPM" button
- **Folder-hint skip**: walks all ancestor folder names from the file's parent up to `base_dir`; if any ancestor matches `BPM_SKIP_FOLDER_HINTS` and does not contain `"loop"`, the file is skipped. Hints include one-shot variants (`"one shot"`, `"1 shot"`, `"single shot"`, etc.), individual drum hits (`"kick"`, `"snare"`, `"hat"`, etc.), and non-rhythmic types (`"fx"`, `"sfx"`, `"field recording"`, etc.). `"loop"` in a folder name overrides the hint — `"Kick Loops"` is still checked. Results cached per folder in `_folder_hint_skip` dict.
- `_BPM_LABELED_RE` — already has `bpm` label
- **Size check**: `path.stat().st_size < config.BPM_RELABEL_MAX_ONESHOT_BYTES` (default 400 KB) → skip. At 48 kHz/16-bit this catches anything shorter than ~2 s stereo / ~4 s mono — well below any realistic 1-bar loop. Uses a plain `stat()` call, no ffprobe.
- Leading-zero check: `m.group(1)[0] == '0'` → number is zero-padded (e.g. `067`) → add folder to `leading_zero_folders` and skip. Post-loop: all findings from any folder in `leading_zero_folders` are dropped, so `101`, `120`, etc. in the same folder are also dismissed.
- Apostrophe check: number immediately followed by `'` → skip (e.g. `90's`)
- Decimal check: number immediately followed by `.digit` → skip (e.g. GPS coords `72.87109`)
- **`_MUSIC_NOTE_TAIL_RE` check**: stem contains a music-note suffix (space + note letter + optional accidental + optional octave, e.g. `" C4"`, `" G#3"`, `" Bb2"`) → skip. Applied in both the pre-pass and the main loop. Catches sparsely-sampled chromatic MIDI packs (e.g. every-3rd-note packs at ~27% density) that would pass all numeric and density filters — e.g. `warm_strings C4 72` where `72` looks like a BPM but the stem ends in a note name.
- **Pre-pass sequential index** (computed before the main loop, before the size filter): iterates all WAV files and collects `(folder, bpm_prefix) → [nums]` without the size filter applied. Any prefix-group with ≥4 files that is perfectly consecutive OR has ≥8 files covering ≥70% of its range is added to `pre_indexed`. Files whose `(folder, bpm_prefix)` is in `pre_indexed` are skipped in the main loop even if they would pass the size filter. This handles MIDI note packs (e.g. note numbers 60–84) where some notes are below 400 KB and the size filter's removals would otherwise create gaps that defeat the density check.
- **Prefix-group sequential filter** (post-loop, applied after leading-zero filter): groups remaining findings by `(folder, stem-prefix-before-the-number)`. A prefix group is dismissed as a numbered sample pack if it has ≥4 files AND either (a) numbers are perfectly consecutive (step=1, no gaps) OR (b) ≥8 files cover ≥70% of the number range — the "dense" path handles packs where a few tracks are simply absent (e.g. 40 of 41 numbers present → density=0.975, still filtered). This handles flat multi-type packs (e.g. Vengeance: `"VFOB2 CL Hihat 60–96"` and `"VFOB2 Kick 60–96"` in the same directory) where the old folder-level check failed. The `"bpm_prefix"` key is stored in each finding's `extra` dict at creation time.

Uses marker phase 10 (distinct from phase 6) so BPM Detection and BPM Relabel don't overwrite each other's folder markers.

**Phase 6 BPM detection skip logic:** Files whose stem already contains a BPM-like pattern (`\d{2,3}bpm` or surrounding separators) are skipped. Folders whose names match `bpm_skip_folder_hints` are also skipped — unless the folder name contains "loop", which overrides the hint (e.g. "Kick Drums" → skip, "Kick Loops" → detect). Hints cover one-shots, FX, field recordings, and individual drum hit types (kick, snare, hat, cymbal, etc.).

**`SyncTracker`** (`sync.py`): Persists in `.s4_sync.json` at the project root (not on any drive). Key format: `"{pair_label}|{rel_path}"` → `{mtime, size, synced_at}`. Tracker is **source-centric** — records source file identity, not USB file location. USB-side reorganisation (moving files into subfolders on USB) is transparent: if the source file hasn't changed (same mtime + size), it's always skipped regardless of where its USB copy ended up.

**`SyncFinding`** (`sync.py`): `status` (`new`/`updated`/`moved`/`deleted`), `pair_label`, `rel_path` (source-relative, old path for `moved`), `source_path`, `usb_path`, `size`. For `moved` status: `moved_to_rel_path`, `moved_to_source_path`, `moved_to_usb_path`. `deleted` findings default `selected=False`. `deleted` findings carry `size` from the tracker entry (required for move matching) and `now_at_rel_path` when an identical file (name + size) still exists in source — set by `_find_current_locations` after `_detect_moves`; means the file moved and its new location is already synced, so the old USB copy is a duplicate. `old_usb_state` (`duplicate`/`differs`/`only_copy`/`missing`, set by `_classify_old_usb`; display text in `sync.OLD_USB_STATE_TEXT`). Sync table columns: `Pair, Status, Size, Source Path, USB Path, Moved To (Source), Note` — full absolute paths, `setWordWrap(False)` + `ElideMiddle` (word-wrap on makes Qt wrap at `/` and show only the first line). `apply_delete_usb` also removes the `._name` sidecar and prunes folders left with only hidden files (`_prune_empty_dirs`, stops at the pair's USB root).

**Move detection** (`sync._detect_moves`): After scanning, cross-references `new` vs `deleted` findings by `(filename_lower, size)`. Unique match → merged into a `moved` finding. Several candidates → `_pick_best_match` picks the one sharing the most trailing path components with the old path; a true tie → left as `deleted` + `new`. Apply action for `moved`: duplicate the old USB file (preserving app conversions) to the new USB path; update tracker; prompt user to delete old USB copy.

**Bootstrap / Register Existing** (`sync.bootstrap_all`): One-time setup. Scans both source and USB per pair; builds a USB stem index (`{usb_folder: {lowercase_stems}}`); registers source files whose stem exists on USB. Files missing from USB are left unregistered → appear as NEW. Uses stem matching (not full filename) to handle format conversions (`.aiff` → `.wav`).

**`MainWindow`** (`gui.py`): `drive_light` (QLabel ●) next to `path_edit` is green/red based on `Path(path_edit).is_dir()`; refreshed on `textChanged` and by `_drive_light_timer` (QTimer, 2 s) via `_update_drive_light()`. Owns a single `QMediaPlayer` + `QAudioOutput` pair (`_player`, `_audio_out`) for audio preview. `_playing_btn` holds the currently-active ▶/⏹ `QPushButton`; `_on_playback_state_changed` resets it to "▶" when playback stops naturally. Player is stopped in `closeEvent`. Eject runs via `EjectWorker` (QObject on a QThread) with a 60 s timeout; `_on_eject_done(success, err)` handles the result on the main thread.

**`SyncTab`** (`gui.py`): Tab 1, always enabled. Uses `main_window.sync_tracker` (a `SyncTracker` instance created at `MainWindow.__init__`). Workers: `SyncCopyWorker` (copy/move/delete), `BootstrapWorker` (register existing). Calls `main_window.set_busy(running)` so caffeinate and global tab locking work during sync operations. Toolbar is two rows: row 1 = `⚡ Sync + Convert` + caption + Setup (`Configure Pairs…`, `Register Existing…`); row 2 = "Step by step:" `1. Scan` → `2. Copy Selected` (`apply_btn`, copies NEW/UPDATED/MOVED only), Select All/None, count, then right-aligned "Cleanup:" `🗑 Delete Old USB Copies` (`delete_btn` → `start_delete_old`, DELETED rows only; enabled via `_update_delete_btn`). Above the pair labels, a two-line rich-text guide tells a returning user what to click. Tooltip text lives in `SyncTab._SCAN_TIP` / `_COPY_TIP` / `_SYNC_CONVERT_TIP` / `_BOOTSTRAP_TIP`; `_update_scan_buttons` prefixes a ⚠ reason when disabled. `⚡ Sync + Convert` chains scan → copy → `Phase1Tab.start_scan()` automatically. If any `deleted` findings exist, it calls `sync.write_deleted_report()` (writes `sync_reports/deleted_sources_<ts>.md` under `config.SYNC_REPORTS_DIR`, gitignored) and adds a "View Deleted List" button to the confirm dialog; clicking it opens the file and re-shows the dialog.

**`NameCleanupTab`** (`gui.py`): Tab 3. Runs three scans in sequence: `scan_bpm_relabel` (phase 10 marker) → `scan_phase_7` (phase 7 marker) → `scan_long_prefix` (phases 2+3 marker). Has a "Not BPM" button (inserted into the toolbar after "Select None") that marks highlighted BPM Relabel rows as reviewed in ProbeCache and removes them from the table immediately. Button is enabled only when BPM Relabel findings are present. **Same file, two renames:** `core.link_name_findings` (called in the combined scan after `scan_phase_7`) sets a Non-ASCII row's target to `romanize_stem(<relabel target stem>)` when the same path also has a BPM Relabel row (original kept in `extra["own_target"]`, restored on "Not BPM"). Apply goes through `core.apply_name_finding(finding, edited, renamed)`, where `renamed` maps original path → current path for the batch; an unedited Non-ASCII target is recomputed from the current name, a hand-edited one wins. Tests: `tests/test_name_cleanup.py`.

Table column layout: `["📂", "▶", "Path", "Type", "File / Folder", "Size", "Detail / Edit"]`. Columns 1 (📂) and 2 (▶ play button) are `Fixed` resize mode at 36px each — the `_rebuild_display` auto-resize loop skips Fixed-mode columns to preserve their widths. The play (▶/⏹) and open-folder (📂) cell widgets are placed by `_add_row_widgets()`, registered as `table._post_render_fn` so they are re-created on every page navigation. `_toggle_preview(btn, path)` delegates to `main_window._player` (a shared `QMediaPlayer`); `main_window._playing_btn` tracks the currently-active button so page navigation can update its icon. `apply_phase_2` (Long Prefix) always re-reads the folder live at apply time so files already renamed by BPM Relabel in the same session are picked up correctly. `scan_long_prefix` truncates a detected prefix at the first BPM match (`_BPM_IN_PREFIX_RE`) so that BPM info is never included in the stripped prefix — if the truncated prefix falls below `MIN_PREFIX_LENGTH` the folder is skipped entirely. `scan_phase_7` (non-ASCII): after marking clean folders, first computes a `dirty` set = all folders with findings plus all their ancestors up to `base_dir`; only folders NOT in `dirty` are marked clean. This prevents a parent folder from being marked clean when all its own direct files are ASCII but a child subfolder contains non-ASCII findings. All three scans (`scan_long_prefix`, `scan_phase_3`, `scan_phase_7`) restrict to `.wav` files only — non-audio files (PDFs, text, etc.) are ignored.
