"""Core scanning and conversion logic for S-4 Sample Converter.

Phase layout:
    1  Format Normalization  — non-WAV + wrong SR/bits → 16-bit 48 kHz WAV (combined)
    2  Prefix Removal        — strip shared prefixes from a folder
    3  Long Filenames        — stems > NAME_LENGTH_LIMIT chars
    4  Stereo → Mono         — dual-mono / one-sided / near-mono detection
    5  Silence Removal       — trim leading / trailing silence
    6  BPM Detection         — detect BPM for rhythmic content, optionally rename
    7  Non-ASCII Rename      — romanize non-ASCII filenames
    8  Folder Collapse       — flatten single-child folder layers
    9  Junk File Deletion    — remove DAW-specific / unreadable file types
"""

import csv
import json
import logging
import os
import re
import shutil
import subprocess
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

from . import config
from .cache import FolderMarkers, ProbeCache


log = logging.getLogger(__name__)


# ============================================================================
# Data classes
# ============================================================================

@dataclass
class AudioInfo:
    duration: float
    bits: int
    sample_rate: int
    channels: int


@dataclass
class Finding:
    phase: int
    path: Path
    reason: str
    current: str = ""
    target: str = ""
    savings_bytes: int = 0
    suggested_name: str = ""
    extra: dict = field(default_factory=dict)
    selected: bool = True


# ============================================================================
# Junk file extensions — DAW-specific, sampler-specific, or unreadable
# ============================================================================

JUNK_EXTENSIONS: frozenset = frozenset({
    ".exs",   # Logic EXS24 sampler
    ".nki",   # Kontakt instrument
    ".nkm",   # Kontakt multiscript
    ".nkr",   # Kontakt resource
    ".sxt",   # Reason NN-XT patch
    ".sfz",   # SFZ sampler
    ".adg",   # Ableton device rack
    ".rx2",   # ReCycle REX2 loop
    ".dwp",   # Maschine project
    ".asd",   # Ableton analysis sidecar
    ".fst",   # FL Studio plugin state
    ".agr",   # Groove pool entry
    ".ncw",   # NI Compressed WAV (can't be decoded by ffmpeg)
    ".mid",   # MIDI (not audio)
    ".midi",  # MIDI variant
    ".mxgrp", # Maschine group
    ".nbkt",  # Maschine template
    ".snd",   # Generic sound file (often proprietary)
    ".kong",  # Reason Kong patch
    ".pgm",   # MPC program file
    ".patch", # Various sampler patch formats
    ".als",   # Ableton Live Set (references audio, doesn't embed it)
    ".cfg",   # Generic config
    ".xpm",   # MPC program
    ".mp4",   # Video files (audio mp4s are converted by Phase 1 first; these are video-only)
})


# ============================================================================
# Helpers
# ============================================================================

def format_bytes(size: int) -> str:
    n, size_f = 0, float(size)
    for label in ["B", "KB", "MB", "GB", "TB"]:
        if size_f < 1024 or label == "TB":
            return f"{size_f:.2f} {label}"
        size_f /= 1024
        n += 1
    return f"{size_f:.2f} TB"


def is_hidden_or_appledouble(p: Path) -> bool:
    return p.name.startswith(".") or p.name.startswith("._")


def _stopped(stop_event) -> bool:
    return bool(stop_event is not None and stop_event.is_set())


def iter_files(base_dir: Path, skip_clean_folders: bool = False,
               phase: Optional[int] = None,
               extensions: Optional[set] = None,
               folder_cb: Optional[Callable[[str], None]] = None,
               stop_event=None) -> Iterator[Path]:
    base_dir = base_dir.resolve()
    for root, dirs, files in os.walk(base_dir):
        if _stopped(stop_event):
            return
        dirs[:] = [d for d in dirs if d not in config.EXCLUDED_FOLDER_NAMES
                   and not d.startswith(".")]
        root_path = Path(root)
        if folder_cb:
            folder_cb(str(root_path))
        if skip_clean_folders and phase is not None and FolderMarkers.is_folder_clean(root_path, phase, extensions):
            dirs.clear()  # don't recurse into subdirs of clean folders
            continue
        for name in files:
            if name.startswith(".s4_"):
                continue
            p = root_path / name
            if is_hidden_or_appledouble(p):
                continue
            if extensions is not None and p.suffix.lower() not in extensions:
                continue
            yield p


def ffprobe(path: Path, cache: Optional[ProbeCache] = None) -> Optional[AudioInfo]:
    if cache is not None:
        cached = cache.get(path)
        if cached is not None:
            return AudioInfo(**cached)

    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries",
             "format=duration:stream=bits_per_sample,bits_per_raw_sample,sample_fmt,sample_rate,channels",
             "-of", "json", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=30,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        info = json.loads(res.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None

    fmt     = info.get("format", {})
    streams = info.get("streams", [])
    if not streams:
        return None
    stream = streams[0]

    try:    duration = float(fmt.get("duration", 0))
    except: duration = 0.0
    try:    sr = int(stream.get("sample_rate", 44100))
    except: sr = 44100
    try:    ch = int(stream.get("channels", 2))
    except: ch = 2

    bits = 16
    for k in ("bits_per_sample", "bits_per_raw_sample"):
        v = stream.get(k)
        if v:
            try:
                b = int(v)
                if b > 0:
                    bits = b
                    break
            except (TypeError, ValueError):
                pass

    if bits == 16:
        sfmt = (stream.get("sample_fmt") or "").lower()
        if "flt" in sfmt or "32" in sfmt:
            bits = 32
        elif "dbl" in sfmt or "64" in sfmt:
            bits = 64
        elif "24" in sfmt:
            bits = 24

    audio_info = AudioInfo(duration=duration, bits=bits, sample_rate=sr, channels=ch)
    if cache is not None:
        cache.set(path, {"duration": audio_info.duration, "bits": audio_info.bits,
                          "sample_rate": audio_info.sample_rate, "channels": audio_info.channels})
    return audio_info


def parallel_ffprobe(paths: List[Path], cache: Optional[ProbeCache],
                     progress_cb: Optional[Callable[[int, int], None]] = None,
                     workers: int = config.PARALLEL_FFPROBE_WORKERS,
                     chunk_size: int = config.FFPROBE_CHUNK_SIZE,
                     file_cb: Optional[Callable[[str], None]] = None,
                     stop_event=None,
                     ) -> List[Tuple[Path, Optional[AudioInfo]]]:
    """Run ffprobe in parallel, processing in chunks to bound memory usage.

    file_cb is called from the calling thread (not OS worker threads) to
    keep Qt signal emissions on the correct thread context.
    stop_event is a threading.Event; when set, queued probes are cancelled and
    only the ones already running (≤ workers) finish, so Stop is near-instant.
    """
    results: List[Tuple[Path, Optional[AudioInfo]]] = []
    total = len(paths)
    done = 0
    for chunk_start in range(0, total, chunk_size):
        if stop_event and stop_event.is_set():
            break
        chunk = paths[chunk_start:chunk_start + chunk_size]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(ffprobe, p, cache): p for p in chunk}
            for fut in as_completed(futures):
                if _stopped(stop_event):
                    for f in futures:   # drop queued probes; only the running ones finish
                        f.cancel()
                    break
                p = futures[fut]
                try:    info = fut.result()
                except: info = None
                results.append((p, info))
                done += 1
                if file_cb:
                    file_cb(str(p))   # called on QThread, not OS worker thread
                if progress_cb:
                    progress_cb(done, total)
        if cache is not None:
            cache.save()  # flush after each chunk — crash-safe resume
    return results


def convert_to_wav(src: Path, dst: Path, target_sr: Optional[str] = None) -> bool:
    target_sr = target_sr or config.FORCE_AR
    cmd = ["ffmpeg", "-y", "-i", str(src)]
    if config.COPY_METADATA:
        cmd += ["-map_metadata", "0"]
    cmd += ["-ar", target_sr, "-f", "wav", "-c:a", config.WAV_CODEC_16, str(dst)]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", timeout=300)
        return res.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def atomic_replace(src: Path, target: Path) -> bool:
    try:
        os.replace(src, target)
        return True
    except OSError:
        return False


def _cleanup_tmp(tmp: Path):
    if tmp.exists():
        try: tmp.unlink()
        except OSError: pass


def open_folder(path: Path) -> None:
    """Open a folder in the system file manager (cross-platform)."""
    import sys
    if sys.platform == "darwin":
        cmd = ["open", str(path)]
    elif sys.platform == "win32":
        cmd = ["explorer", str(path)]
    else:
        cmd = ["xdg-open", str(path)]
    try:
        subprocess.run(cmd, check=False)
    except OSError:
        pass


def check_drive_present(base_dir: Path) -> bool:
    return base_dir.exists() and base_dir.is_dir()


def _propagate_ancestor_markers(base_dir: Path, seed_folders, phase: int) -> None:
    """Mark seed_folders and all their ancestors up to (not including) base_dir.

    Writes/refreshes .s4_phase{N} markers so that iter_files with
    skip_clean_folders can fire dirs.clear() at the highest level possible,
    making subsequent fast scans traverse only the folders that actually changed.

    base_dir itself is intentionally never marked: it has no pair-level context
    and marking it would cause dirs.clear() to skip everything on the next scan,
    including folders that received new files via sync.
    """
    visited: set = set(seed_folders)
    for folder in list(seed_folders):
        if folder == base_dir:
            continue  # never mark the drive root
        FolderMarkers.mark_folder(folder, phase)
        parent = folder.parent
        while parent != base_dir and parent not in visited:
            FolderMarkers.mark_folder(parent, phase)
            visited.add(parent)
            parent = parent.parent


# ============================================================================
# Phase 1: Format Normalization — non-WAV + wrong SR/bits in one scan
# ============================================================================

def scan_phase_1(base_dir: Path, cache: ProbeCache, only_new: bool = False,
                 progress_cb: Optional[Callable[[int, int], None]] = None,
                 file_cb: Optional[Callable[[str], None]] = None,
                 stop_event=None,
                 ) -> List[Finding]:
    """Flag all audio files that need format correction.

    Non-WAV files → convert to WAV.
    WAV files at wrong sample rate or wrong bit depth → re-encode.
    Target: 48 000 Hz, 16-bit PCM.
    """
    findings: List[Finding] = []
    all_exts  = config.NON_WAV_AUDIO_EXTS | {".wav"}

    # Track every folder iter_files visits (folder_cb fires for both skipped-clean
    # and actively-walked folders) so we can back-propagate markers up the ancestor
    # chain even when all_candidates is empty (all leaf folders already marked).
    _visited_folders: List[Path] = []

    def _folder_cb(path: str) -> None:
        _visited_folders.append(Path(path))
        if file_cb:
            file_cb(path)

    all_candidates = list(iter_files(base_dir, skip_clean_folders=only_new, phase=1,
                                     extensions=all_exts, folder_cb=_folder_cb, stop_event=stop_event))

    if not all_candidates:
        # All leaf folders were already marked clean; iter_files skipped them all.
        # Propagate markers up to the first level below base_dir so the next fast
        # scan fires dirs.clear() at the top-level pair folders and returns in <1s.
        if only_new and _visited_folders and not _stopped(stop_event):
            _propagate_ancestor_markers(base_dir, set(_visited_folders), phase=1)
        return findings

    results   = parallel_ffprobe(all_candidates, cache, progress_cb, file_cb=file_cb, stop_event=stop_event)
    target_sr = int(config.FORCE_AR)
    folder_has_findings: set = set()

    for path, info in results:
        if info is None:
            continue
        suf = path.suffix.lower()

        if suf != ".wav":
            dst = path.with_suffix(".wav")
            if dst.exists():
                continue
            findings.append(Finding(
                phase=1, path=path,
                reason=f"{suf.upper()[1:]} → WAV",
                current=f"{suf.upper()[1:]}, {info.sample_rate} Hz, {info.bits}-bit",
                target="48000 Hz, 16-bit WAV",
                extra={"type": "non_wav"},
            ))
            folder_has_findings.add(path.parent)
        else:
            wrong_sr   = info.sample_rate != target_sr
            wrong_bits = info.bits != 16
            if not wrong_sr and not wrong_bits:
                continue
            parts = []
            if wrong_sr:   parts.append(f"{info.sample_rate} Hz → 48000 Hz")
            if wrong_bits: parts.append(f"{info.bits}-bit → 16-bit")
            findings.append(Finding(
                phase=1, path=path,
                reason=", ".join(parts),
                current=f"{info.sample_rate} Hz, {info.bits}-bit",
                target="48000 Hz, 16-bit",
                extra={"type": "wav_format"},
            ))
            folder_has_findings.add(path.parent)

    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    visited_folders = {p.parent for p in all_candidates}
    clean_folders   = visited_folders - folder_has_findings
    if not folder_has_findings:
        # Everything is clean — safe to propagate markers up the ancestor chain
        # so the next fast scan can skip entire subtrees in one check.
        _propagate_ancestor_markers(
            base_dir, clean_folders | set(_visited_folders), phase=1
        )
    else:
        for folder in clean_folders:
            FolderMarkers.mark_folder(folder, phase=1)

    return findings



def apply_phase_1(finding: Finding) -> bool:
    src   = finding.path
    ftype = finding.extra.get("type", "wav_format")

    if ftype == "non_wav":
        dst = src.with_suffix(".wav")
        if dst.exists():
            return False
        tmp = dst.with_name(dst.stem + ".__tmp__.wav")
        if not convert_to_wav(src, tmp):
            _cleanup_tmp(tmp)
            return False
        if not atomic_replace(tmp, dst):
            _cleanup_tmp(tmp)
            return False
        if config.DELETE_ORIGINAL:
            try: src.unlink()
            except OSError: pass
    else:
        tmp = src.with_name(src.stem + ".__tmp__.wav")
        if not convert_to_wav(src, tmp):
            _cleanup_tmp(tmp)
            return False
        if not atomic_replace(tmp, src):
            _cleanup_tmp(tmp)
            return False

    FolderMarkers.invalidate(src.parent)
    return True


# ============================================================================
# Phase 2: Common prefix removal
# ============================================================================

_BPM_IN_PREFIX_RE = re.compile(
    r'(?<!\d)(?:\d{2,3}\s*bpm|(?:[6-9]\d|1\d{2}|2[0-2]\d)(?=[_\s]|$))',
    re.IGNORECASE,
)


def detect_common_prefix(filenames: List[str]) -> str:
    if len(filenames) < 2:
        return ""
    p = os.path.commonprefix(filenames)
    if len(p) < config.MIN_PREFIX_LENGTH:
        return ""
    for sep in [" - ", "_-_", "_", " ", "-"]:
        if sep in p:
            idx = p.rfind(sep)
            if idx >= config.MIN_PREFIX_LENGTH - len(sep):
                p = p[:idx + len(sep)]
                break
    else:
        if len(p) < config.MIN_PREFIX_LENGTH:
            return ""

    # Never include BPM info in the strippable prefix — losing BPM from a
    # filename is worse than having a long name.  Truncate before the first
    # BPM token and re-trim to the nearest word boundary.
    bpm_m = _BPM_IN_PREFIX_RE.search(p)
    if bpm_m:
        p = p[:bpm_m.start()].rstrip(" _-")
        if len(p) < config.MIN_PREFIX_LENGTH:
            return ""

    return p


def scan_phase_2(folder: Path, cache: Optional[ProbeCache] = None) -> Optional[Finding]:
    if not folder.is_dir():
        return None
    try:
        files = [f for f in folder.iterdir()
                 if f.is_file() and not is_hidden_or_appledouble(f)]
    except OSError:
        return None
    if len(files) < config.MIN_GROUP_SIZE:
        return None
    file_names = sorted([f.name for f in files])
    prefix = detect_common_prefix(file_names)
    if not prefix:
        return None
    if all(len(n) <= config.PREFIX_SKIP_LENGTH for n in file_names):
        return None
    return Finding(
        phase=2, path=folder,
        reason=f"Shared prefix in {len(file_names)} files",
        current=file_names[0],
        target=file_names[0][len(prefix):] if file_names[0].startswith(prefix) else file_names[0],
        suggested_name=prefix,
        extra={"prefix": prefix,
               "affected_files": [str(f) for f in files if f.name.startswith(prefix)]},
    )


def apply_phase_2(finding: Finding, override_prefix: Optional[str] = None,
                   replacement_prefix: Optional[str] = None,
                   log_cb: Optional[callable] = None) -> int:
    prefix = override_prefix if override_prefix is not None else finding.extra.get("prefix", "")
    if not prefix:
        if log_cb:
            log_cb("apply_phase_2: no prefix — nothing to strip")
        return 0

    # Always re-read the folder live so files renamed by earlier phases
    # (e.g. BPM Relabel) are included and stale scan-time paths are avoided.
    folder = finding.path
    try:
        candidates = [
            p for p in folder.iterdir()
            if p.is_file() and not is_hidden_or_appledouble(p)
            and p.name.startswith(prefix)
        ]
    except OSError as e:
        if log_cb:
            log_cb(f"apply_phase_2: cannot read folder: {e}")
        return 0

    if not candidates:
        if log_cb:
            log_cb(f"apply_phase_2: no files found starting with {prefix!r}")
        return 0

    count = 0
    for p in candidates:
        if not p.exists():
            if log_cb:
                log_cb(f"  skip (not found): {p.name}")
            continue
        if not p.name.startswith(prefix):
            if log_cb:
                log_cb(f"  skip (prefix mismatch): {p.name!r} does not start with {prefix!r}")
            continue
        new_name = p.name[len(prefix):]
        if replacement_prefix:
            new_name = replacement_prefix + new_name
        if not new_name or new_name == p.suffix:
            if log_cb:
                log_cb(f"  skip (empty result): {p.name!r} → {new_name!r}")
            continue
        new_path = p.with_name(new_name)
        if new_path.exists():
            if log_cb:
                log_cb(f"  skip (target exists): {new_name}")
            continue
        try:
            p.rename(new_path)
            count += 1
        except OSError as e:
            if log_cb:
                log_cb(f"  skip (rename error): {p.name} → {new_name}: {e}")
    if count:
        FolderMarkers.invalidate(folder)
    return count


def scan_phase_2_all(base_dir: Path, only_new: bool = False,
                     progress_cb: Optional[Callable[[int, int], None]] = None,
                     file_cb: Optional[Callable[[str], None]] = None,
                     stop_event=None,
                     cache: Optional[ProbeCache] = None,
                     ) -> List[Finding]:
    """Scan every subfolder under base_dir for shared filename prefixes."""
    folders: List[Path] = []
    for root, dirs, _ in os.walk(base_dir):
        dirs[:] = [d for d in dirs if d not in config.EXCLUDED_FOLDER_NAMES
                   and not d.startswith(".")]
        root_path = Path(root)
        if only_new and FolderMarkers.is_folder_clean(root_path, 2):
            continue
        folders.append(root_path)

    findings: List[Finding] = []
    folders_with_findings: set = set()
    for i, folder in enumerate(folders, 1):
        if stop_event and stop_event.is_set():
            break
        if progress_cb:
            progress_cb(i, len(folders))
        if file_cb:
            file_cb(str(folder))
        finding = scan_phase_2(folder)
        if finding:
            findings.append(finding)
            folders_with_findings.add(folder)

    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in set(folders) - folders_with_findings:
        FolderMarkers.mark_folder(folder, phase=2)
    return findings


def scan_long_prefix(
    base_dir: Path,
    only_new: bool = False,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    file_cb: Optional[Callable[[str], None]] = None,
    stop_event=None,
) -> List[Finding]:
    """Find folders where files exceed S4_DISPLAY_LIMIT and share a prefix that can be stripped."""
    folders: List[Path] = []
    for root, dirs, _ in os.walk(base_dir):
        dirs[:] = [d for d in dirs if d not in config.EXCLUDED_FOLDER_NAMES
                   and not d.startswith(".")]
        root_path = Path(root)
        if only_new and FolderMarkers.is_folder_clean(root_path, 2):
            continue
        folders.append(root_path)

    findings: List[Finding] = []
    folders_with_findings: set = set()
    total = len(folders)
    for i, folder in enumerate(folders, 1):
        if stop_event and stop_event.is_set():
            break
        if progress_cb and i % 50 == 0:
            progress_cb(i, total)
        if file_cb:
            file_cb(str(folder))

        try:
            all_files = [
                f for f in folder.iterdir()
                if f.is_file() and f.suffix.lower() == ".wav"
                and not is_hidden_or_appledouble(f)
            ]
        except OSError:
            continue

        if len(all_files) < config.MIN_GROUP_SIZE:
            continue

        long_files = [f for f in all_files if len(f.name) > config.S4_DISPLAY_LIMIT]
        if not long_files:
            continue

        file_names = sorted([f.name for f in all_files])
        prefix = detect_common_prefix(file_names)
        if not prefix:
            continue

        # If the detected prefix contains BPM info (e.g. "SP_TSVI_136bpm_kit_boca_trance_"),
        # truncate it to stop just before the BPM so the BPM survives in the filename.
        # e.g. prefix → "SP_TSVI_" and files become "136bpm_kit_boca_trance_kick.wav".
        bpm_in_pfx = _BPM_IN_PREFIX_RE.search(prefix)
        if bpm_in_pfx:
            prefix = prefix[:bpm_in_pfx.start()]
            if len(prefix) < config.MIN_PREFIX_LENGTH:
                continue

        # At least one long file must start with the prefix and have content after it.
        benefiting = [
            f for f in long_files
            if f.name.startswith(prefix) and len(f.name) - len(prefix) > len(f.suffix)
        ]
        if not benefiting:
            continue

        n_long = len(long_files)
        n_total = len(all_files)
        findings.append(Finding(
            phase=2, path=folder,
            reason=f"{n_long} of {n_total} files exceed S4 display limit",
            current=prefix,
            target="",
            extra={
                "prefix": prefix,
                "affected_files": [str(f) for f in all_files if f.name.startswith(prefix)],
                "n_long": n_long,
                "n_total": n_total,
                "type": "long_prefix",
            },
        ))
        folders_with_findings.add(folder)

    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in set(folders) - folders_with_findings:
        FolderMarkers.mark_folder(folder, phase=2)
    if progress_cb:
        progress_cb(total, total)
    return findings


# ============================================================================
# Phase 3: Long filename cleanup
# ============================================================================

def suggest_short_names(name: str) -> List[str]:
    stem, suffix = Path(name).stem, Path(name).suffix
    suggestions  = []
    s1 = re.sub(r"[_\-\s]+", "", stem)
    if s1 and s1 != stem:
        suggestions.append(s1 + suffix)
    m = re.search(r"(\d+)\s*([a-zA-Z]+)", stem)
    if m:
        suggestions.append(f"{m.group(1)}{m.group(2)}{suffix}")
    if len(stem) > 15:
        suggestions.append("..." + stem[-15:] + suffix)
    words = re.findall(r"[A-Za-z0-9]+", stem)
    if words:
        initials = "".join(w[0] for w in words if w)
        if len(initials) >= 2:
            suggestions.append(initials + suffix)
    seen, result = set(), []
    for s in suggestions:
        if s not in seen and s != name:
            seen.add(s)
            result.append(s)
    return result


def scan_phase_3(base_dir: Path, only_new: bool = False,
                 progress_cb: Optional[Callable[[int, int], None]] = None,
                 file_cb: Optional[Callable[[str], None]] = None,
                 stop_event=None,
                 ) -> List[Finding]:
    findings             = []
    folder_has_findings: set = set()
    all_files = list(iter_files(base_dir, skip_clean_folders=only_new, phase=3, extensions={".wav"}, stop_event=stop_event))
    total     = len(all_files)
    for i, path in enumerate(all_files):
        if stop_event and stop_event.is_set():
            break
        if progress_cb and i % 50 == 0:
            progress_cb(i, total)
        if file_cb:
            file_cb(str(path))
        if len(path.stem) > config.NAME_LENGTH_LIMIT:
            suggestions = suggest_short_names(path.name)
            findings.append(Finding(
                phase=3, path=path,
                reason=f"{len(path.stem)} chars",
                current=path.name, target="",
                suggested_name=suggestions[0] if suggestions else "",
                extra={"suggestions": suggestions},
            ))
            folder_has_findings.add(path.parent)
    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in {p.parent for p in all_files} - folder_has_findings:
        FolderMarkers.mark_folder(folder, phase=3)
    if progress_cb:
        progress_cb(total, total)
    return findings


def apply_phase_3(finding: Finding, new_name: str) -> bool:
    src = finding.path
    if not new_name:
        return False
    if not new_name.endswith(src.suffix):
        new_name += src.suffix
    new_path = src.with_name(new_name)
    if new_path.exists():
        return False
    try:
        src.rename(new_path)
        FolderMarkers.invalidate(src.parent)
        return True
    except OSError:
        return False


# ============================================================================
# Phase 8: Single-child folder collapse
# ============================================================================

def scan_phase_8(
    base_dir: Path,
    only_new: bool = False,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    file_cb: Optional[Callable[[str], None]] = None,
    stop_event=None,
) -> List[Finding]:
    """Find folders that contain exactly one subfolder and nothing else.

    These can be flattened: move the child's contents up one level and
    delete the now-empty child folder. Findings are sorted deepest-first
    so that nested collapses apply correctly in a single pass.
    """
    findings             = []
    folders_with_findings: set = set()
    folders: List[Path] = []
    for root, dirs, _ in os.walk(base_dir):
        dirs[:] = [d for d in dirs
                   if d not in config.EXCLUDED_FOLDER_NAMES and not d.startswith(".")]
        root_path = Path(root)
        if root_path == base_dir:
            continue  # never collapse into root
        if only_new and FolderMarkers.is_folder_clean(root_path, 8):
            continue
        folders.append(root_path)

    total = len(folders)
    for i, folder in enumerate(folders):
        if stop_event and stop_event.is_set():
            break
        if progress_cb and i % 50 == 0:
            progress_cb(i, total)
        if file_cb:
            file_cb(str(folder))
        try:
            visible = [e for e in folder.iterdir() if not is_hidden_or_appledouble(e)]
        except OSError:
            continue
        if len(visible) != 1 or not visible[0].is_dir():
            continue
        child = visible[0]
        try:
            child_count = sum(1 for e in child.iterdir() if not is_hidden_or_appledouble(e))
        except OSError:
            continue
        try:    loc = str(folder.relative_to(base_dir))
        except: loc = str(folder)
        findings.append(Finding(
            phase=8,
            path=folder,
            reason=f"Contains only '{child.name}'",
            current=loc,
            target=loc,
            extra={"child": child.name, "child_path": str(child), "child_count": child_count},
        ))
        folders_with_findings.add(folder)

    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in set(folders) - folders_with_findings:
        FolderMarkers.mark_folder(folder, phase=8)
    findings.sort(key=lambda f: len(f.path.parts), reverse=True)
    if progress_cb:
        progress_cb(total, total)
    return findings


def apply_phase_8(finding: Finding) -> bool:
    """Move all contents of the single child folder up into the parent, then delete child."""
    parent = finding.path
    child  = Path(finding.extra["child_path"])
    if not parent.is_dir() or not child.is_dir():
        return False
    try:
        for item in list(child.iterdir()):
            if is_hidden_or_appledouble(item):
                continue
            dest = parent / item.name
            if dest.exists():
                return False
            item.rename(dest)
        # Remove the now-empty child folder, including any leftover hidden files
        # (.DS_Store, ._* AppleDouble) that macOS leaves behind on FAT32 drives.
        shutil.rmtree(str(child), ignore_errors=True)
        if child.exists():
            return False
        FolderMarkers.invalidate(parent)
        return True
    except OSError:
        return False


# ============================================================================
# Phase 9: Junk file deletion
# ============================================================================

def scan_junk_files(
    base_dir: Path,
    only_new: bool = False,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    file_cb: Optional[Callable[[str], None]] = None,
    stop_event=None,
) -> List[Finding]:
    """Find files with extensions in JUNK_EXTENSIONS."""
    findings             = []
    folder_has_findings: set = set()
    all_files = list(iter_files(base_dir, skip_clean_folders=only_new, phase=9,
                                extensions=JUNK_EXTENSIONS, stop_event=stop_event))
    total = len(all_files)
    for i, path in enumerate(all_files):
        if stop_event and stop_event.is_set():
            break
        if progress_cb and i % 100 == 0:
            progress_cb(i, total)
        if file_cb:
            file_cb(str(path))
        if path.suffix.lower() in JUNK_EXTENSIONS:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            findings.append(Finding(
                phase=9, path=path,
                reason=f"Junk file type ({path.suffix.lower()})",
                current=path.name,
                target="",
                savings_bytes=size,
                extra={"ext": path.suffix.lower()},
            ))
            folder_has_findings.add(path.parent)
    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in {p.parent for p in all_files} - folder_has_findings:
        FolderMarkers.mark_folder(folder, phase=9)
    if progress_cb:
        progress_cb(total, total)
    return findings


def apply_delete_junk(finding: Finding) -> bool:
    """Delete a junk file and invalidate its folder's marker."""
    try:
        finding.path.unlink()
        FolderMarkers.invalidate(finding.path.parent)
        return True
    except OSError:
        return False


def cascade_cleanup(
    base_dir: Path,
    status_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[int, int]:
    """After deleting junk files, clean up the tree:
    1. Delete newly-empty folders (bottom-up).
    2. Flatten any single-child folders that appeared after deletions.
    Returns (empty_folders_deleted, folders_flattened).
    status_cb(msg) is called with human-readable progress messages.
    """
    if status_cb:
        status_cb("Cascade — pass 1: removing empty folders…")

    empty_deleted = 0
    for root, dirs, files in os.walk(base_dir, topdown=False):
        root_path = Path(root)
        if root_path == base_dir:
            continue
        if is_hidden_or_appledouble(root_path):
            continue
        try:
            visible = [
                p for p in root_path.iterdir()
                if not is_hidden_or_appledouble(p)
                and p.name not in config.EXCLUDED_FOLDER_NAMES
            ]
            if not visible:
                # Delete hidden leftover files first, then rmdir.
                for p in root_path.iterdir():
                    try:
                        p.unlink()
                    except OSError:
                        pass
                root_path.rmdir()
                FolderMarkers.invalidate(root_path.parent)
                empty_deleted += 1
                if status_cb and empty_deleted % 100 == 0:
                    status_cb(f"Cascade — {empty_deleted:,} empty folders removed…")
        except OSError:
            pass

    if status_cb:
        status_cb(f"Cascade — pass 2: flattening single-child layers…")

    # Flatten single-child folder layers (phase 8 logic).
    flattened = 0
    candidates = scan_phase_8(base_dir, only_new=False)
    for finding in candidates:
        if status_cb:
            try:
                name = finding.path.relative_to(base_dir)
            except ValueError:
                name = finding.path.name
            status_cb(f"Cascade — flattening '{name}'")
        if apply_phase_8(finding):
            flattened += 1

    if status_cb:
        status_cb(f"Cascade — done  ({empty_deleted:,} empty folders, {flattened} layers)")

    return empty_deleted, flattened


# ============================================================================
# Phase 4: Stereo → Mono detection
# ============================================================================

@dataclass
class StereoAnalysis:
    max_diff_db: float
    peak_l_db: float
    peak_r_db: float
    classification: str
    keep_channel: str = "L"


def analyze_stereo(path: Path) -> Optional[StereoAnalysis]:
    def _peak_db(filter_expr: str) -> Optional[float]:
        c = ["ffmpeg", "-v", "info", "-nostdin", "-i", str(path),
             "-af", filter_expr + ",astats=metadata=1:reset=0", "-f", "null", "-"]
        try:
            res = subprocess.run(c, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 encoding="utf-8", errors="replace", timeout=60)
        except (subprocess.TimeoutExpired, OSError):
            return None
        for line in res.stderr.split("\n"):
            if "Peak level dB:" in line:
                val = line.split("Peak level dB:")[-1].strip()
                if val == "-inf":
                    return -float("inf")
                try:
                    return float(val)
                except ValueError:
                    pass
        return None

    peak_l    = _peak_db("pan=mono|c0=c0")
    peak_r    = _peak_db("pan=mono|c0=c1")
    peak_diff = _peak_db("pan=mono|c0=c0-c1")

    if peak_l is None or peak_r is None or peak_diff is None:
        return None

    keep_channel = "mix"
    if peak_l > peak_r + config.STEREO_PEAK_IMBALANCE_DB:
        classification, keep_channel = "one_side", "L"
    elif peak_r > peak_l + config.STEREO_PEAK_IMBALANCE_DB:
        classification, keep_channel = "one_side", "R"
    elif peak_diff <= config.STEREO_STRICT_THRESHOLD_DB:
        classification = "dual_mono"
    elif peak_diff <= config.STEREO_LOOSE_THRESHOLD_DB:
        classification = "near_mono"
    else:
        classification = "true_stereo"

    return StereoAnalysis(max_diff_db=peak_diff, peak_l_db=peak_l, peak_r_db=peak_r,
                          classification=classification, keep_channel=keep_channel)


def scan_phase_4(base_dir: Path, cache: ProbeCache, only_new: bool = False,
                 include_near_mono: bool = False,
                 progress_cb: Optional[Callable[[int, int], None]] = None,
                 file_cb: Optional[Callable[[str], None]] = None,
                 stop_event=None,
                 ) -> List[Finding]:
    findings             = []
    folder_has_findings: set = set()
    candidates = list(iter_files(base_dir, skip_clean_folders=only_new, phase=4, extensions={".wav"}, stop_event=stop_event))
    if not candidates:
        return findings

    probe_results = parallel_ffprobe(candidates, cache, progress_cb=progress_cb, file_cb=file_cb, stop_event=stop_event)
    stereo_files  = [p for p, info in probe_results if info is not None and info.channels == 2]

    max_bytes = config.ANALYSIS_MAX_SIZE_MB * 1024 * 1024 if config.ANALYSIS_MAX_SIZE_MB > 0 else None

    for i, path in enumerate(stereo_files, 1):
        if stop_event and stop_event.is_set():
            break
        if progress_cb:
            progress_cb(i, len(stereo_files))
        if file_cb:
            file_cb(str(path))
        try:
            stat = path.stat()
        except OSError:
            continue
        if max_bytes and stat.st_size > max_bytes:
            continue
        key    = f"stereo|{path}|{stat.st_mtime:.0f}|{stat.st_size}"
        cached = cache._data.get(key) if cache else None
        if cached is not None:
            analysis = StereoAnalysis(**cached)
        else:
            analysis = analyze_stereo(path)
            if analysis is not None and cache is not None:
                cache._data[key] = {"max_diff_db": analysis.max_diff_db,
                                     "peak_l_db": analysis.peak_l_db,
                                     "peak_r_db": analysis.peak_r_db,
                                     "classification": analysis.classification,
                                     "keep_channel": analysis.keep_channel}
                cache._dirty = True
        if analysis is None:
            continue

        flag = sel = False
        if analysis.classification in ("dual_mono", "one_side"):
            flag = sel = True
        elif analysis.classification == "near_mono" and include_near_mono:
            flag = True
        if not flag:
            continue

        try:    sz = path.stat().st_size
        except: continue
        diff_str = ("-inf dB (identical)" if analysis.max_diff_db == -float("inf")
                    else f"{analysis.max_diff_db:.1f} dB")
        reason_map = {"dual_mono": "Channels identical",
                      "one_side":  f"Mono in {analysis.keep_channel} only",
                      "near_mono": "Channels nearly identical"}
        findings.append(Finding(
            phase=4, path=path,
            reason=reason_map.get(analysis.classification, analysis.classification),
            current=f"Stereo ({format_bytes(sz)}), L-R diff: {diff_str}",
            target=f"Mono ({format_bytes(sz // 2)})",
            savings_bytes=sz - sz // 2, selected=sel,
            extra={"classification": analysis.classification,
                   "keep_channel": analysis.keep_channel,
                   "peak_l_db": analysis.peak_l_db,
                   "peak_r_db": analysis.peak_r_db,
                   "max_diff_db": analysis.max_diff_db},
        ))
        folder_has_findings.add(path.parent)
    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in {p.parent for p in candidates} - folder_has_findings:
        FolderMarkers.mark_folder(folder, phase=4)
    return findings


def apply_phase_4(finding: Finding) -> bool:
    src  = finding.path
    keep = finding.extra.get("keep_channel", "mix")
    pan  = {"L": "mono|c0=c0", "R": "mono|c0=c1", "mix": "mono|c0=0.5*c0+0.5*c1"}
    tmp  = src.with_name(src.stem + ".__tmp__.wav")
    cmd  = ["ffmpeg", "-y", "-v", "error", "-nostdin", "-i", str(src),
             "-af", f"pan={pan.get(keep, pan['mix'])}",
             "-c:a", config.WAV_CODEC_16, "-ar", config.FORCE_AR, str(tmp)]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", timeout=300)
        if res.returncode != 0:
            _cleanup_tmp(tmp)
            return False
    except (subprocess.TimeoutExpired, OSError):
        _cleanup_tmp(tmp)
        return False
    if not atomic_replace(tmp, src):
        _cleanup_tmp(tmp)
        return False
    FolderMarkers.invalidate(src.parent)
    return True


# ============================================================================
# Phase 5: Silence removal
# ============================================================================

def detect_silence_bounds(path: Path,
                           info: Optional[AudioInfo] = None,
                           ) -> Optional[Tuple[float, float]]:
    if info is None:
        info = ffprobe(path)
    if info is None or info.duration <= 0:
        return None

    noise = f"{config.SILENCE_THRESHOLD_DB}dB"
    dur   = str(config.SILENCE_MIN_DURATION)
    # silencedetect logs at INFO level — needs -v info to appear in stderr
    cmd   = ["ffmpeg", "-v", "info", "-nostdin", "-i", str(path),
              "-af", f"silencedetect=noise={noise}:duration={dur}",
              "-f", "null", "-"]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        return None

    starts: List[float] = []
    ends:   List[float] = []
    for line in res.stderr.split("\n"):
        if "silence_start:" in line:
            try:    starts.append(float(line.split("silence_start:")[-1].strip()))
            except: pass
        elif "silence_end:" in line:
            try:    ends.append(float(line.split("silence_end:")[1].split("|")[0].strip()))
            except: pass

    lead = trail = 0.0
    if starts and starts[0] <= 0.05 and ends:
        lead = ends[0]
    if starts:
        last_start = starts[-1]
        last_end   = ends[-1] if len(ends) >= len(starts) else info.duration
        if last_end >= info.duration - 0.1 or len(ends) < len(starts):
            if last_start > lead:
                trail = info.duration - last_start
    return (lead, trail)


_LOOP_BPM_RE = re.compile(r'(?<!\d)(\d{2,3})\s?bpm', re.IGNORECASE)


def loop_hint(path: Path, base_dir: Optional[Path] = None) -> str:
    """Why this file is probably a loop ("" if it doesn't look like one).

    Loops keep their silence on purpose: an offbeat hi-hat starts with silence,
    and trimming either end changes the loop length so it drifts off the grid.
    """
    m = _LOOP_BPM_RE.search(path.stem)
    if m and 60 <= int(m.group(1)) <= 220:
        return f"{m.group(1)} BPM in name"
    if "loop" in path.stem.lower():
        return "'loop' in name"
    for parent in path.parents:
        if base_dir is not None and parent == base_dir:
            break
        if "loop" in parent.name.lower():
            return f"in '{parent.name}' folder"
    return ""


def scan_phase_5(base_dir: Path, cache: ProbeCache, only_new: bool = False,
                 progress_cb: Optional[Callable[[int, int], None]] = None,
                 file_cb: Optional[Callable[[str], None]] = None,
                 stop_event=None,
                 ) -> List[Finding]:
    findings             = []
    folder_has_findings: set = set()
    candidates = list(iter_files(base_dir, skip_clean_folders=only_new, phase=5, extensions={".wav"}, stop_event=stop_event))
    if not candidates:
        return findings

    max_bytes = config.ANALYSIS_MAX_SIZE_MB * 1024 * 1024 if config.ANALYSIS_MAX_SIZE_MB > 0 else None

    for i, path in enumerate(candidates, 1):
        if progress_cb:
            progress_cb(i, len(candidates))
        if stop_event and stop_event.is_set():
            break
        if file_cb:
            file_cb(str(path))
        try:    stat = path.stat()
        except: continue
        if max_bytes and stat.st_size > max_bytes:
            continue
        key    = f"silence|{path}|{stat.st_mtime:.0f}|{stat.st_size}"
        cached = cache._data.get(key) if cache else None
        if cached is not None:
            lead, trail, duration = cached["lead"], cached["trail"], cached["duration"]
        else:
            info   = ffprobe(path, cache)
            bounds = detect_silence_bounds(path, info)
            if bounds is None:
                continue
            lead, trail = bounds
            duration    = info.duration if info else 0.0
            if cache is not None:
                cache._data[key] = {"lead": lead, "trail": trail, "duration": duration}
                cache._dirty = True

        if lead < config.SILENCE_MIN_DURATION and trail < config.SILENCE_MIN_DURATION:
            continue
        trimmed = max(0.0, duration - lead - trail)
        savings = int(stat.st_size * (lead + trail) / duration) if duration > 0 else 0
        hint = loop_hint(path, base_dir)
        findings.append(Finding(
            phase=5, path=path,
            reason=f"Lead {lead:.2f}s  Trail {trail:.2f}s",
            current=f"{duration:.2f}s",
            target=f"~{trimmed:.2f}s",
            savings_bytes=savings,
            # Likely loops start unticked: their silence is usually intentional
            selected=not hint,
            extra={"lead": lead, "trail": trail, "duration": duration, "loop_hint": hint},
        ))
        folder_has_findings.add(path.parent)
    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in {p.parent for p in candidates} - folder_has_findings:
        FolderMarkers.mark_folder(folder, phase=5)
    return findings


def apply_phase_5(finding: Finding) -> bool:
    src   = finding.path
    lead  = finding.extra.get("lead", 0.0)
    trail = finding.extra.get("trail", 0.0)
    if lead < config.SILENCE_MIN_DURATION and trail < config.SILENCE_MIN_DURATION:
        return False

    noise_p = f"{config.SILENCE_THRESHOLD_DB}dB"
    dur_p   = str(config.SILENCE_MIN_DURATION)
    base_f  = f"silenceremove=start_periods=1:start_threshold={noise_p}:start_duration={dur_p}:detection=peak"

    filters = []
    if lead  >= config.SILENCE_MIN_DURATION: filters.append(base_f)
    if trail >= config.SILENCE_MIN_DURATION: filters += ["areverse", base_f, "areverse"]

    tmp = src.with_name(src.stem + ".__tmp__.wav")
    cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin", "-i", str(src),
           "-af", ",".join(filters), "-c:a", config.WAV_CODEC_16, "-ar", config.FORCE_AR, str(tmp)]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", timeout=300)
        if res.returncode != 0:
            _cleanup_tmp(tmp)
            return False
    except (subprocess.TimeoutExpired, OSError):
        _cleanup_tmp(tmp)
        return False
    if not atomic_replace(tmp, src):
        _cleanup_tmp(tmp)
        return False
    FolderMarkers.invalidate(src.parent)
    return True


# ============================================================================
# Phase 6: BPM Detection
# ============================================================================

def detect_bpm(path: Path, info: AudioInfo) -> Optional[Tuple[float, float]]:
    """Return (bpm, confidence) for rhythmic content, or None.

    Three filters before trusting any result:
    1. Duration gate  — skips one-shots (< BPM_MIN_DURATION) and long recordings
    2. Beat event count — rhythmic files produce many regular beat events
    3. Consistency score — loop BPM estimates converge; non-rhythmic ones scatter

    Also applies a half/double correction to land estimates in the target range,
    and checks parent folder name against skip hints.
    """
    if info.duration < config.BPM_MIN_DURATION or info.duration > config.BPM_MAX_DURATION:
        return None

    # Folder hint: skip known non-loop folders
    folder_lower = path.parent.name.lower()
    if "loop" not in folder_lower and any(hint in folder_lower for hint in config.BPM_SKIP_FOLDER_HINTS):
        return None

    try:
        import aubio  # type: ignore
    except ImportError:
        log.warning("aubio not installed — BPM detection unavailable. Run: pip install aubio")
        return None

    hop_s = 512
    try:
        src   = aubio.source(str(path), samplerate=0, hop_size=hop_s)
        tempo = aubio.tempo("default", 1024, hop_s, src.samplerate)
    except Exception:
        return None

    beats: List[float] = []
    try:
        while True:
            samples, read = src()
            if tempo(samples):
                bpm_est = tempo.get_bpm()
                if bpm_est > 0:
                    beats.append(bpm_est)
            if read < hop_s:
                break
    except Exception:
        return None

    # Filter 2: require minimum beat event count
    if len(beats) < config.BPM_MIN_BEATS:
        return None

    # Filter 3: measure consistency on the last ¾ of estimates (detector settles over time)
    stable   = beats[len(beats) // 4:]
    mean_bpm = sum(stable) / len(stable)
    std_dev  = (sum((b - mean_bpm) ** 2 for b in stable) / len(stable)) ** 0.5

    # Confidence: 0–1, higher = more consistent estimates
    relative_std = std_dev / mean_bpm if mean_bpm > 0 else 1.0
    confidence   = max(0.0, 1.0 - relative_std * 5)

    if confidence < config.BPM_MIN_CONFIDENCE:
        return None

    # Half/double correction to land in musical target range
    bpm     = mean_bpm
    lo, hi  = config.BPM_TARGET_MIN, config.BPM_TARGET_MAX
    if bpm < lo and bpm * 2 <= hi * 1.1:
        bpm *= 2
    elif bpm > hi and bpm / 2 >= lo * 0.9:
        bpm /= 2

    if not (lo <= bpm <= hi):
        return None

    return (round(bpm), round(confidence, 2))


_BPM_IN_NAME_RE = re.compile(
    r'(?:^|[_\s\-])(\d{2,3})(?:bpm|[_\s\-]|$)',
    re.IGNORECASE,
)

# A number already correctly formatted: digits with NO space before "bpm".
# "138bpm" → skip.  "138 BPM" → NOT matched here (needs reformatting).
_BPM_LABELED_RE = re.compile(r'(?:^|[_\s\-])(\d{2,3})bpm(?:[_\s\-]|$)', re.IGNORECASE)

# Detects "NNN BPM" (space between number and word) — needs collapsing to "NNNbpm".
_BPM_SPACED_RE = re.compile(r'(\s+)(bpm)(?=[_\s\-]|$)', re.IGNORECASE)

# Any standalone 2-3 digit number not attached to a letter/digit on either side.
_BPM_STANDALONE_RE = re.compile(r'(?<![a-zA-Z0-9])(\d{2,3})(?![a-zA-Z0-9])')

# Valid BPM range for relabeling — filters out track numbers (1-59) and
# implausible values (>220).
_BPM_RELABEL_RANGE = range(60, 221)

# Detects a musical note name at the tail of a stem, preceded by whitespace.
# Matches patterns like " E3", " G#4", " C-2", " G6_0001" (Kontakt round-robin).
# Used to skip MIDI chromatic note samples whose leading number is the MIDI
# note number, not a BPM — regardless of how sparse their pitches are.
_MUSIC_NOTE_TAIL_RE = re.compile(r'\s[A-G][#b]?-?\d+(?:_\d+)?$')


def _stem_has_bpm(path: Path) -> bool:
    """Return True if the filename already contains a BPM-like number."""
    return bool(_BPM_IN_NAME_RE.search(path.stem))


def scan_bpm_relabel(
    base_dir: Path,
    only_new: bool = False,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    file_cb: Optional[Callable[[str], None]] = None,
    stop_event=None,
    cache: Optional[ProbeCache] = None,
) -> List[Finding]:
    """Find WAV files with a bare BPM number (anywhere in the stem) and suggest
    inserting the 'bpm' label so the S-4 recognises it.

    Matches numbers 60–220 that appear standalone (not glued to letters) and
    are not already followed by 'bpm'.  Track numbers like '13' are ignored
    because they fall outside the BPM range.

    Folders where the candidate numbers form a consecutive integer sequence
    (e.g. 61, 62, … 81) are silently skipped — those are sample-pack track
    indices, not BPMs.  Files the user has explicitly marked via
    cache.mark_bpm_relabel_reviewed() are also skipped permanently.
    """
    findings: List[Finding] = []
    # Phase 10 is the marker ID for BPM relabel — distinct from phase 6 (BPM
    # detection) so the two scans don't interfere even though both are phase=6
    # in their Finding objects.
    all_files = list(iter_files(base_dir, skip_clean_folders=only_new, phase=10, extensions={".wav"}, stop_event=stop_event))
    total = len(all_files)

    # Pre-pass: collect BPM-range numbers from ALL files (size filter not applied)
    # to determine which (folder, prefix) groups are numbered sample packs.
    # Without this, the size filter can remove enough files to create artificial
    # gaps that push a pack's density below the sequential-filter threshold
    # (e.g. MIDI note packs where some notes are short and others are long).
    _pre_by_prefix: dict = defaultdict(list)
    for _path in all_files:
        _stem = _path.stem
        if _BPM_LABELED_RE.search(_stem):
            continue
        for _m in _BPM_STANDALONE_RE.finditer(_stem):
            _num = int(_m.group(1))
            if _num not in _BPM_RELABEL_RANGE:
                continue
            if _m.group(1)[0] == '0':
                break  # zero-padded — whole-folder check handled separately
            if _MUSIC_NOTE_TAIL_RE.search(_stem):
                break  # whole file is a MIDI note sample — don't count it
            _after = _stem[_m.end():]
            if _after.startswith("'") or re.match(r'\.\d', _after) or re.match(r'bpm', _after, re.IGNORECASE):
                continue
            _pre_by_prefix[(_path.parent, _stem[:_m.start()])].append(_num)
            break  # only first qualifying number per file

    pre_indexed: set = set()  # (folder, bpm_prefix) pairs identified as numbered packs
    for (_pfolder, _ppfx), _pnums in _pre_by_prefix.items():
        _pnums = sorted(set(_pnums))
        _span = _pnums[-1] - _pnums[0] + 1 if len(_pnums) >= 2 else 1
        _dens = len(_pnums) / _span
        if len(_pnums) >= 4 and (
            _pnums[-1] - _pnums[0] == len(_pnums) - 1
            or (len(_pnums) >= 8 and _dens >= 0.7)
        ):
            pre_indexed.add((_pfolder, _ppfx))

    # Folders where any file has a zero-padded number (067, 082, …) — the whole
    # folder is treated as zero-padded sample indices, not BPMs.
    leading_zero_folders: set = set()
    # Cache folder-hint skip results: True = this folder (or an ancestor) is a
    # known one-shot / non-loop folder and all its files should be skipped.
    _folder_hint_skip: dict = {}
    for i, path in enumerate(all_files):
        if stop_event and stop_event.is_set():
            break
        if progress_cb and i % 100 == 0:
            progress_cb(i, total)
        if file_cb:
            file_cb(str(path))
        # Skip files inside one-shot / non-loop ancestor folders.  Walk from the
        # immediate parent up to base_dir and check each folder name against the
        # hint list.  "loop" in the folder name overrides the hint (a folder
        # named "One Shot Loops" still contains loops).
        _folder = path.parent
        if _folder not in _folder_hint_skip:
            try:
                _parts = _folder.relative_to(base_dir).parts
            except ValueError:
                _parts = (_folder.name,)
            _folder_hint_skip[_folder] = any(
                "loop" not in _p.lower()
                and any(h in _p.lower() for h in config.BPM_SKIP_FOLDER_HINTS)
                for _p in _parts
            )
        if _folder_hint_skip[_folder]:
            continue
        # Skip files the user has permanently dismissed as "not a BPM".
        if cache is not None and cache.is_bpm_relabel_reviewed(path):
            continue
        # Skip files below the one-shot size threshold — too short to be a loop.
        try:
            if path.stat().st_size < config.BPM_RELABEL_MAX_ONESHOT_BYTES:
                continue
        except OSError:
            pass
        stem = path.stem
        # Skip files that already carry a proper 'bpm' label.
        if _BPM_LABELED_RE.search(stem):
            continue
        # Skip MIDI chromatic note samples — stem ends with a note name like
        # " E3", " G#4", " C-2", " G6_0001" (Kontakt round-robin suffix).
        if _MUSIC_NOTE_TAIL_RE.search(stem):
            continue
        # Find the first standalone number in BPM range that needs a 'bpm' label.
        candidate = None
        for m in _BPM_STANDALONE_RE.finditer(stem):
            num = int(m.group(1))
            if num not in _BPM_RELABEL_RANGE:
                continue
            if m.group(1)[0] == '0':
                # Zero-padded index (067, 082, …) — mark whole folder as indexed pack.
                leading_zero_folders.add(path.parent)
                continue
            after = stem[m.end():]
            spaced = _BPM_SPACED_RE.match(after)
            if spaced:
                # "138 BPM" → "138bpm": collapse the space between number and word.
                new_stem = stem[:m.end()] + 'bpm' + after[len(spaced.group(1)) + len(spaced.group(2)):]
                candidate = (m, num, new_stem)
                break
            if re.match(r'bpm', after, re.IGNORECASE):
                # Already "138bpm" — the _BPM_LABELED_RE above should have caught this,
                # but skip to be safe.
                continue
            if after.startswith("'"):
                # Decade/possessive suffix like "90's" — not a BPM.
                continue
            if re.match(r'\.\d', after):
                # Decimal number like a GPS coordinate (e.g. "135.7744…") — not a BPM.
                continue
            # Bare number with no 'bpm' at all → insert it directly after the number.
            candidate = (m, num, stem[:m.end()] + 'bpm' + after)
            break
        if candidate is None:
            continue
        m, num, new_stem = candidate
        # Skip files whose prefix-group was identified as a numbered pack in the
        # pre-pass (evaluated before the size filter to avoid artificial gaps).
        if (path.parent, stem[:m.start()]) in pre_indexed:
            continue
        new_name = new_stem + path.suffix
        findings.append(Finding(
            phase=6, path=path,
            reason="Missing 'bpm' label",
            current=path.name,
            target=new_name,
            selected=True,
            extra={
                "bpm": num,
                "bpm_prefix": stem[:m.start()],  # text before the number, used for prefix-group sequential check
                "conf_label": "—",
                "duration": None,
                "type": "relabel",
            },
        ))

    # Post-filter 1: folders where any number was zero-padded — every number in
    # that folder is a sample index regardless of its own leading digit.
    if leading_zero_folders:
        findings = [f for f in findings if f.path.parent not in leading_zero_folders]

    # Post-filter 2: prefix-group sequential check.
    # Groups findings by (folder, stem-prefix-before-the-number) and drops any
    # group that looks like a numbered sample pack rather than BPM labels.
    # Two cases are caught:
    #   Perfect:  ≥4 files, no gaps (step=1 throughout)
    #   Dense:    ≥8 files covering ≥70% of their number range (handles packs
    #             where a few numbers are simply absent, e.g. track 64 missing
    #             from a 60–100 set → density 40/41 = 0.975, still filtered)
    # This handles flat multi-type packs like Vengeance where "VFOB2 CL Hihat 60–96"
    # and "VFOB2 Kick 60–96" share a folder — the folder-level check would see 333
    # pooled numbers and fail, but each prefix group is evaluated independently.
    by_prefix: dict = defaultdict(list)
    for f in findings:
        key = (f.path.parent, f.extra.get("bpm_prefix", ""))
        by_prefix[key].append(f)

    sequential_ids: set = set()
    for (_folder, _prefix), flist in by_prefix.items():
        nums = sorted(f.extra["bpm"] for f in flist)
        span = nums[-1] - nums[0] + 1 if len(nums) >= 2 else 1
        density = len(nums) / span
        is_sequential = len(nums) >= 4 and (
            # perfect: every number in the range is present
            (nums[-1] - nums[0] == len(nums) - 1)
            # dense: ≥8 files fill ≥70% of their range (a few gaps allowed)
            or (len(nums) >= 8 and density >= 0.7)
        )
        if is_sequential:
            sequential_ids.update(id(f) for f in flist)

    dirty_folders: set = set()
    filtered: List[Finding] = []
    for f in findings:
        if id(f) not in sequential_ids:
            filtered.append(f)
            dirty_folders.add(f.path.parent)
    findings = filtered

    # Mark every scanned folder that ended up with no findings.
    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in {p.parent for p in all_files} - dirty_folders:
        FolderMarkers.mark_folder(folder, phase=10)

    if progress_cb:
        progress_cb(total, total)
    return findings


def scan_phase_6(base_dir: Path, cache: ProbeCache, only_new: bool = False,
                 progress_cb: Optional[Callable[[int, int], None]] = None,
                 file_cb: Optional[Callable[[str], None]] = None,
                 stop_event=None,
                 ) -> List[Finding]:
    """Detect BPM for WAV files that appear to be rhythmic loops."""
    findings             = []
    folder_has_findings: set = set()
    candidates = list(iter_files(base_dir, skip_clean_folders=only_new, phase=6, extensions={".wav"}, stop_event=stop_event))
    if not candidates:
        return findings

    # First pass: use cached probe data to filter by duration (fast)
    # Also skip files whose names already contain a BPM value.
    probe_results = parallel_ffprobe(candidates, cache, progress_cb=progress_cb, file_cb=file_cb, stop_event=stop_event)
    duration_candidates = [
        (p, info) for p, info in probe_results
        if info is not None
        and config.BPM_MIN_DURATION <= info.duration <= config.BPM_MAX_DURATION
        and not _stem_has_bpm(p)
    ]

    total = len(duration_candidates)
    for i, (path, info) in enumerate(duration_candidates, 1):
        if stop_event and stop_event.is_set():
            break
        if progress_cb:
            progress_cb(i, total)
        if file_cb:
            file_cb(str(path))

        try:    stat = path.stat()
        except: continue
        key    = f"bpm|{path}|{stat.st_mtime:.0f}|{stat.st_size}"
        cached = cache._data.get(key) if cache else None

        if cached is not None:
            bpm_val    = cached.get("bpm")
            confidence = cached.get("confidence")
            if bpm_val is None:
                continue  # previously tried and failed — skip
        else:
            result = detect_bpm(path, info)
            if cache is not None:
                # Cache both successes and failures (None = not rhythmic)
                cache._data[key] = {"bpm": result[0] if result else None,
                                     "confidence": result[1] if result else None}
                cache._dirty = True
            if result is None:
                continue
            bpm_val, confidence = result

        if bpm_val is None:
            continue

        bpm_prefix = f"{int(bpm_val)}bpm_"
        new_name   = bpm_prefix + path.name

        conf_label = ("High" if confidence >= 0.75 else
                      "Med"  if confidence >= 0.50 else "Low")

        findings.append(Finding(
            phase=6, path=path,
            reason=f"{int(bpm_val)} BPM",
            current=path.name,
            target=new_name,
            selected=(confidence >= 0.75),  # auto-select high confidence; med/low opt-in
            extra={"bpm": bpm_val, "confidence": confidence,
                   "conf_label": conf_label, "duration": info.duration},
        ))
        folder_has_findings.add(path.parent)

    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in {p.parent for p in candidates} - folder_has_findings:
        FolderMarkers.mark_folder(folder, phase=6)
    return findings


def apply_phase_6(finding: Finding, new_name: str) -> bool:
    """Rename file with BPM prefix."""
    src = finding.path
    if not new_name:
        return False
    if not new_name.endswith(src.suffix):
        new_name += src.suffix
    new_path = src.with_name(new_name)
    if new_path.exists():
        return False
    try:
        src.rename(new_path)
        FolderMarkers.invalidate(src.parent)
        return True
    except OSError:
        return False


# ============================================================================
# Phase 7: Non-ASCII filename romanization
# ============================================================================

def _is_chinese(char: str) -> bool:
    cp = ord(char)
    return (
        0x4E00 <= cp <= 0x9FFF    # CJK Unified Ideographs
        or 0x3400 <= cp <= 0x4DBF  # CJK Extension A
        or 0xF900 <= cp <= 0xFAFF  # CJK Compatibility Ideographs
    )


def romanize_stem(stem: str) -> str:
    """Transliterate a filename stem to ASCII.

    Uses pypinyin for Chinese characters (better pinyin output) and unidecode
    for all other non-ASCII: accented Latin, Cyrillic, hiragana, hangul, etc.
    """
    if stem.isascii():
        return stem

    try:
        from pypinyin import lazy_pinyin, Style as PinyinStyle
        _pypinyin = lazy_pinyin
        _pinyin_normal = PinyinStyle.NORMAL
    except ImportError:
        _pypinyin = None

    try:
        from unidecode import unidecode as _uni
    except ImportError:
        _uni = None

    parts = []
    cjk_buf = []

    def flush_cjk():
        if not cjk_buf:
            return
        text = "".join(cjk_buf)
        if _pypinyin is not None:
            parts.append("".join(_pypinyin(text, style=_pinyin_normal)))
        elif _uni is not None:
            parts.append(_uni(text))
        else:
            parts.extend(cjk_buf)
        cjk_buf.clear()

    for char in stem:
        if _is_chinese(char):
            cjk_buf.append(char)
        else:
            flush_cjk()
            if char.isascii():
                parts.append(char)
            elif _uni is not None:
                t = _uni(char).strip()
                if t and t != "[?]":
                    parts.append(t)
    flush_cjk()

    result = "".join(parts)
    result = re.sub(r'([_\- ]){2,}', r'\1', result)
    return result.strip("_- ")


def scan_phase_7(
    base_dir: Path,
    only_new: bool = False,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    file_cb: Optional[Callable[[str], None]] = None,
    stop_event=None,
) -> List[Finding]:
    """Flag files with non-ASCII stems and suggest romanized alternatives."""
    findings             = []
    folder_has_findings: set = set()
    all_files = list(iter_files(base_dir, skip_clean_folders=only_new, phase=7, extensions={".wav"}, stop_event=stop_event))
    total = len(all_files)
    for i, path in enumerate(all_files):
        if stop_event and stop_event.is_set():
            break
        if progress_cb and i % 50 == 0:
            progress_cb(i, total)
        if file_cb:
            file_cb(str(path))
        stem = path.stem
        if stem.isascii():
            continue
        # Skip stems whose only non-ASCII characters are typographic punctuation or
        # symbols (en dash, em dash, copyright, etc.) — these rarely need renaming
        # and produce noisy false positives.  Only flag if there is at least one
        # non-ASCII letter (Unicode general category starts with 'L').
        if not any(
            not c.isascii() and unicodedata.category(c).startswith("L")
            for c in stem
        ):
            continue
        romanized = romanize_stem(stem)
        if not romanized or romanized == stem:
            continue
        non_ascii = "".join(sorted(set(c for c in stem if not c.isascii())))
        findings.append(Finding(
            phase=7,
            path=path,
            reason=f"Non-ASCII: {non_ascii[:30]}",
            current=path.name,
            target=romanized,
            extra={"non_ascii": non_ascii},
        ))
        folder_has_findings.add(path.parent)
    # Also exclude ancestors of finding folders: a parent folder must not be
    # marked clean if any of its subdirectories still have pending findings.
    # Without this, a parent with only ASCII direct files gets a clean marker
    # that blocks descent on the next fast scan, hiding non-ASCII children.
    dirty: set = set(folder_has_findings)
    for f in folder_has_findings:
        ancestor = f.parent
        while ancestor != base_dir and ancestor not in dirty:
            dirty.add(ancestor)
            ancestor = ancestor.parent
    if _stopped(stop_event):  # stopped early: unchecked folders must not be marked clean
        return findings
    for folder in {p.parent for p in all_files} - dirty:
        FolderMarkers.mark_folder(folder, phase=7)
    if progress_cb:
        progress_cb(total, total)
    return findings


def apply_phase_7(finding: Finding, new_name: str = "") -> bool:
    """Rename file to its romanized stem (or a user-supplied name)."""
    src = finding.path
    name = (new_name or finding.target).strip()
    if not name:
        return False
    if not name.endswith(src.suffix):
        name += src.suffix
    new_path = src.with_name(name)
    if new_path.exists():
        return False
    try:
        src.rename(new_path)
        FolderMarkers.invalidate(src.parent)
        return True
    except OSError:
        return False


# ============================================================================
# Name Cleanup: chaining several renames of the same file
# ============================================================================

def link_name_findings(findings: List[Finding]) -> None:
    """When one file has both a BPM Relabel (phase 6) and a Non-ASCII (phase 7)
    finding, show the Non-ASCII target as the final name (BPM label + romanized).

    The original Non-ASCII target is kept in extra["own_target"] so it can be
    restored if the BPM row is dismissed ("Not BPM").
    """
    relabel = {f.path: f for f in findings
               if f.phase == 6 and f.extra.get("type") == "relabel"}
    for f in findings:
        if f.phase == 7 and f.path in relabel:
            f.extra["own_target"] = f.target
            f.target = romanize_stem(Path(relabel[f.path].target).stem)


def apply_name_finding(finding: Finding, edited: str, renamed: dict) -> bool:
    """Apply a BPM Relabel (phase 6) or Non-ASCII (phase 7) rename.

    renamed maps original path -> current path for files already renamed
    earlier in the same batch, so a second rename of the same file works on
    its new name instead of failing on the old one. Updated on success.
    For Non-ASCII, an unedited target is recomputed from the current name
    (keeps a BPM label added earlier in the batch); a hand-edited name wins.
    """
    cur = renamed.get(finding.path, finding.path)
    edited = (edited or "").strip()
    if finding.phase == 7:
        name = edited if edited and edited != finding.target else romanize_stem(cur.stem)
        ok = apply_phase_7(replace(finding, path=cur), name)
    elif finding.phase == 6:
        name = edited or finding.target
        ok = apply_phase_6(replace(finding, path=cur), name)
    else:
        raise ValueError(f"not a rename finding: phase {finding.phase}")
    if ok:
        if not name.endswith(cur.suffix):
            name += cur.suffix
        renamed[finding.path] = cur.with_name(name)
    return ok


# ============================================================================
# Report / Export
# ============================================================================

def generate_report(base_dir: Path, cache: ProbeCache) -> Tuple[Path, Path]:
    """Generate a CSV file list + Markdown summary of the sample library.

    Uses cached probe data — fast, no re-scanning. BPM data included if
    Phase 6 has been run previously (cached).

    Returns (csv_path, md_path).
    """
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path  = base_dir / f"s4_report_{timestamp}.csv"
    md_path   = base_dir / f"s4_report_{timestamp}.md"

    all_exts   = config.NON_WAV_AUDIO_EXTS | {".wav"}
    rows       = []
    total_size = 0
    fmt_counts: dict = {}
    sr_counts:  dict = {}
    bit_counts: dict = {}
    ch_counts:  dict = {}
    bpm_found  = 0

    for path in iter_files(base_dir, extensions=all_exts):
        info = ffprobe(path, cache)
        try:    sz = path.stat().st_size
        except: sz = 0
        total_size += sz

        fmt = path.suffix.upper()[1:]
        fmt_counts[fmt] = fmt_counts.get(fmt, 0) + 1

        bpm_val = conf_val = ""
        try:
            stat   = path.stat()
            b_key  = f"bpm|{path}|{stat.st_mtime:.0f}|{stat.st_size}"
            b_data = cache._data.get(b_key) if cache else None
            if b_data and b_data.get("bpm") is not None:
                bpm_val  = str(int(b_data["bpm"]))
                conf_val = str(b_data.get("confidence", ""))
                bpm_found += 1
        except OSError:
            pass

        if info:
            sr_counts [str(info.sample_rate)] = sr_counts .get(str(info.sample_rate), 0) + 1
            bit_counts[str(info.bits)]         = bit_counts.get(str(info.bits), 0) + 1
            ch_counts [str(info.channels)]     = ch_counts .get(str(info.channels), 0) + 1

        rows.append({
            "path":        str(path.relative_to(base_dir)),
            "filename":    path.name,
            "format":      fmt,
            "sample_rate": info.sample_rate if info else "",
            "bit_depth":   info.bits        if info else "",
            "channels":    info.channels    if info else "",
            "duration_s":  f"{info.duration:.2f}" if info else "",
            "bpm":         bpm_val,
            "bpm_conf":    conf_val,
            "size_bytes":  sz,
            "size":        format_bytes(sz),
        })

    # --- CSV ---
    fieldnames = ["path", "filename", "format", "sample_rate", "bit_depth",
                  "channels", "duration_s", "bpm", "bpm_conf", "size_bytes", "size"]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)

    # --- Markdown ---
    target_sr   = int(config.FORCE_AR)
    wrong_sr    = sum(1 for r in rows if r["sample_rate"] and int(r["sample_rate"]) != target_sr)
    wrong_bits  = sum(1 for r in rows if r["bit_depth"]   and int(r["bit_depth"])   != 16)
    non_wav     = sum(1 for r in rows if r["format"] != "WAV")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# S-4 Sample Library Report\n\n")
        f.write(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}  \n")
        f.write(f"Path: `{base_dir}`\n\n")
        f.write(f"## Summary\n\n")
        f.write(f"| | |\n|---|---|\n")
        f.write(f"| Total files | {len(rows):,} |\n")
        f.write(f"| Total size  | {format_bytes(total_size)} |\n")
        f.write(f"| Files with BPM detected | {bpm_found} |\n\n")

        if non_wav or wrong_sr or wrong_bits:
            f.write(f"## ⚠ Needs Attention\n\n")
            if non_wav:    f.write(f"- **{non_wav}** non-WAV files — run Phase 1\n")
            if wrong_sr:   f.write(f"- **{wrong_sr}** WAVs at wrong sample rate — run Phase 1\n")
            if wrong_bits: f.write(f"- **{wrong_bits}** WAVs at wrong bit depth — run Phase 1\n")
            f.write("\n")

        def _section(title: str, counts: dict, unit: str = ""):
            f.write(f"## {title}\n\n")
            for k, v in sorted(counts.items(), key=lambda x: -x[1]):
                f.write(f"- {k}{unit}: {v:,} files\n")
            f.write("\n")

        _section("Formats",      fmt_counts)
        _section("Sample Rates", sr_counts,  " Hz")
        _section("Bit Depths",   bit_counts, "-bit")
        _section("Channels",     {("Mono" if k == "1" else "Stereo" if k == "2" else k): v
                                   for k, v in ch_counts.items()})

        f.write(f"*Full file list: [{csv_path.name}]({csv_path.name})*\n")

    return csv_path, md_path


# ============================================================================
# Folder marker bookkeeping + logging
# ============================================================================

def mark_folders_processed(base_dir: Path) -> int:
    count = 0
    for root, dirs, _ in os.walk(base_dir):
        dirs[:] = [d for d in dirs if d not in config.EXCLUDED_FOLDER_NAMES
                   and not d.startswith(".")]
        FolderMarkers.mark_folder(Path(root), phase=1)
        count += 1
    return count


def setup_logging(base_dir: Path, verbose: bool = False) -> None:
    log_file = base_dir / config.LOG_FILE_NAME
    fmt      = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    root     = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers = []
    try:
        fh = logging.FileHandler(log_file)
        fh.setFormatter(fmt)
        fh.setLevel(logging.DEBUG)
        root.addHandler(fh)
    except OSError:
        pass
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    ch.setLevel(logging.INFO if verbose else logging.WARNING)
    root.addHandler(ch)
