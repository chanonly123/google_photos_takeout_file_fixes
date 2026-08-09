#!/usr/bin/env python3
"""Restore capture dates and metadata from Google Photos Takeout JSON sidecars.

Walks a Takeout folder recursively, pairs each media file with its sidecar,
and writes photoTakenTime / GPS / description / people back into the file.

Dry-run by default; pass --apply to actually write.
"""

from __future__ import annotations

import argparse
import collections
import csv
import ctypes
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from ctypes import wintypes

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

MEDIA_EXT = {
    ".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".webp", ".tif", ".tiff",
    ".mov", ".mp4", ".3gp", ".avi", ".m4v", ".mkv", ".mts",
}
VIDEO_EXT = {".mov", ".mp4", ".3gp", ".avi", ".m4v", ".mkv", ".mts"}

# Takeout frequently transcodes a file but keeps the original extension: ~70% of
# .HEIC and ~75% of .PNG in a real export are actually JPEG. ExifTool refuses to
# write when content and extension disagree, so routing and writing both key off
# the real type reported by FileTypeExtension, not the filename.
VIDEO_TYPES = {"MOV", "MP4", "M4V", "3GP", "3G2", "AVI", "MKV", "M2TS", "MTS"}
XMP_ONLY_TYPES = {"PNG", "GIF", "WEBP"}  # no EXIF segment to write into
EXT_FAMILY = {
    "jpg": {"JPG"}, "jpeg": {"JPG"},
    "heic": {"HEIC", "HEIF"}, "heif": {"HEIC", "HEIF"},
    "png": {"PNG"}, "gif": {"GIF"}, "webp": {"WEBP"},
    "tif": {"TIFF"}, "tiff": {"TIFF"},
    "mov": {"MOV", "MP4", "M4V"}, "mp4": {"MOV", "MP4", "M4V"}, "m4v": {"MOV", "MP4", "M4V"},
    "3gp": {"3GP", "3G2"}, "avi": {"AVI"}, "mkv": {"MKV"}, "mts": {"M2TS", "MTS"},
}

SUFFIX = "supplemental-metadata"
NAME_LIMIT = 51  # Google truncates the whole sidecar filename to this

COUNTER_RE = re.compile(r"\((\d+)\)$")
EDIT_RE = re.compile(
    r"(?i)-(edited|edit|modifi\w*|bearbeitet|editado|modificato|redigerad)$"
)
EXIFTOOL_VER_URL = "https://exiftool.org/ver.txt"
# exiftool.org only keeps the current production build; SourceForge hosts every
# Windows zip and its release API always points at the latest one.
EXIFTOOL_RELEASE_API = "https://sourceforge.net/projects/exiftool/best_release.json"
EXIFTOOL_SF_URL = "https://sourceforge.net/projects/exiftool/files/exiftool-{ver}{arch}.zip/download"

VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")

# 26h = max real UTC offset span (-12..+14); anything beyond isn't a timezone artifact
DEFAULT_CONFLICT_HOURS = 26.0
DATE_TOLERANCE_S = 2


# --------------------------------------------------------------------------
# progress
# --------------------------------------------------------------------------

def progress(done: int, total: int, label: str, width: int = 28) -> None:
    """Single-line percentage bar, rewritten in place."""
    pct = (done / total * 100) if total else 100.0
    filled = int(width * pct / 100)
    bar = "#" * filled + "-" * (width - filled)
    sys.stdout.write(f"\r  [{bar}] {pct:5.1f}%  {done}/{total} {label}")
    sys.stdout.flush()
    if done >= total:
        sys.stdout.write("\n")


# --------------------------------------------------------------------------
# exiftool bootstrap
# --------------------------------------------------------------------------

def find_exiftool() -> str | None:
    local = os.path.join(VENDOR, "exiftool.exe")
    if os.path.isfile(local):
        return local
    return shutil.which("exiftool")


def download_exiftool(assume_yes: bool = False) -> str:
    """Fetch the official portable Windows build into vendor/."""
    if not assume_yes:
        print("ExifTool was not found. It is required to write HEIC/MOV metadata.")
        reply = input(f"Download the official build into {VENDOR}? [y/N] ").strip().lower()
        if reply not in ("y", "yes"):
            sys.exit("Aborted. Install ExifTool manually or re-run with --yes.")

    urls: list[str] = []
    try:  # authoritative: whatever SourceForge currently serves for Windows
        with urllib.request.urlopen(EXIFTOOL_RELEASE_API, timeout=30) as fh:
            release = json.load(fh)
        win = release.get("platform_releases", {}).get("windows", {})
        if win.get("url"):
            urls.append(win["url"])
            print(f"  latest Windows build: {win.get('filename', '').lstrip('/')}")
    except Exception:
        pass
    try:  # fallback: construct the name from the published version
        with urllib.request.urlopen(EXIFTOOL_VER_URL, timeout=30) as fh:
            ver = fh.read().decode().strip()
        urls += [EXIFTOOL_SF_URL.format(ver=ver, arch=a) for a in ("_64", "_32")]
    except Exception:
        pass
    if not urls:
        sys.exit("Could not determine the ExifTool download URL.")

    os.makedirs(VENDOR, exist_ok=True)
    zip_path = os.path.join(VENDOR, "exiftool.zip")

    last_err = None
    for url in urls:
        try:
            print(f"  downloading {url.split('?')[0]}")
            with urllib.request.urlopen(url, timeout=180) as src, open(zip_path, "wb") as dst:
                total = int(src.headers.get("Content-Length") or 0)
                got = 0
                while chunk := src.read(262144):
                    dst.write(chunk)
                    got += len(chunk)
                    if total:
                        progress(got, total, "bytes")
                if not total:
                    print(f"  {got} bytes")
            if zipfile.is_zipfile(zip_path):
                break
            last_err = RuntimeError("downloaded file is not a zip")
        except Exception as exc:  # try the next candidate URL
            last_err = exc
    else:
        sys.exit(f"Could not download ExifTool: {last_err}")

    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(VENDOR)
    os.remove(zip_path)

    # Newer builds ship exiftool-<ver>_64/exiftool(-k).exe alongside exiftool_files/.
    for dirpath, _, files in os.walk(VENDOR):
        for fn in files:
            if fn.lower().startswith("exiftool") and fn.lower().endswith(".exe"):
                src = os.path.join(dirpath, fn)
                dst = os.path.join(dirpath, "exiftool.exe")
                if src != dst:
                    os.replace(src, dst)
                if dirpath != VENDOR:
                    # hoist the whole build folder's contents up to vendor/
                    for item in os.listdir(dirpath):
                        target = os.path.join(VENDOR, item)
                        if os.path.exists(target):
                            shutil.rmtree(target) if os.path.isdir(target) else os.remove(target)
                        shutil.move(os.path.join(dirpath, item), target)
                exe = os.path.join(VENDOR, "exiftool.exe")
                subprocess.run([exe, "-ver"], check=True, capture_output=True)
                print(f"  installed {exe}")
                return exe
    sys.exit("Downloaded archive did not contain exiftool.exe")


def ensure_exiftool(assume_yes: bool = False) -> str:
    return find_exiftool() or download_exiftool(assume_yes)


# --------------------------------------------------------------------------
# persistent exiftool process
# --------------------------------------------------------------------------

class ExifTool:
    """Wraps `exiftool -stay_open` so we pay process startup once, not 7,500 times."""

    def __init__(self, exe: str):
        self.exe = exe
        self.proc = None

    def __enter__(self):
        # stderr must NOT be merged into stdout: ExifTool warnings would land in
        # the middle of the -j JSON stream and break parsing.
        self.proc = subprocess.Popen(
            [self.exe, "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", bufsize=1,
        )
        return self

    def __exit__(self, *exc):
        if self.proc:
            try:
                self.proc.stdin.write("-stay_open\nFalse\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()

    def execute(self, *args: str) -> str:
        self.proc.stdin.write("\n".join(args) + "\n-execute\n")
        self.proc.stdin.flush()
        out = []
        while True:
            line = self.proc.stdout.readline()
            if not line:
                break
            if line.rstrip("\r\n").endswith("{ready}"):
                out.append(line.rstrip("\r\n").rsplit("{ready}", 1)[0])
                break
            out.append(line)
        return "".join(out)

    def read_tags(self, paths: list[str], tags: list[str]) -> dict[str, dict]:
        """Batch-read tags. Returns {sourcefile: {tag: value}}."""
        # No -fast2: it can skip metadata in videos. Tag names come back bare
        # (no group prefix), so READ_TAGS must be unqualified.
        # Never pass -q here: in -stay_open mode it suppresses the {ready} marker
        # and the reader below blocks forever. -fast2 is also avoided as it can
        # skip video metadata.
        args = ["-j", "-n", "-m", "-charset", "filename=utf8"]
        args += [f"-{t}" for t in tags]
        args += paths
        raw = self.execute(*args).strip()
        start, end = raw.find("["), raw.rfind("]")
        if start == -1 or end <= start:
            return {}
        try:
            records = json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            return {}
        return {os.path.normcase(os.path.abspath(r["SourceFile"])): r for r in records}


# --------------------------------------------------------------------------
# sidecar matching  (validated at 99.97% over 7,510 files)
# --------------------------------------------------------------------------

def strip_counter(stem: str) -> tuple[str, str | None]:
    m = COUNTER_RE.search(stem)
    return (stem[: m.start()], m.group(1)) if m else (stem, None)


def sidecar_base(name: str) -> tuple[str, str | None]:
    """Sidecar filename -> (media name it describes, counter)."""
    stem, cnt = strip_counter(name[:-5])
    i = stem.rfind(".")
    if i != -1:
        tail = stem[i + 1:]
        if tail and SUFFIX.startswith(tail):  # any truncation of ".supplemental-metadata"
            return stem[:i], cnt
    return stem, cnt


def expected_sidecar(media_name: str, counter: str | None = None) -> str:
    """Reproduce Google's naming: append the suffix, truncate to 51 chars, re-add counter."""
    stem = (media_name + "." + SUFFIX)[: NAME_LIMIT - 5]
    return stem + (f"({counter})" if counter else "") + ".json"


def canonical(media_name: str) -> tuple[str, str, str | None]:
    """-> (canonical original name, core stem, counter)"""
    stem, ext = os.path.splitext(media_name)
    core, cnt = strip_counter(stem)
    core = EDIT_RE.sub("", core)
    return core + ext, core, cnt


def match_directory(dirpath: str, files: list[str]) -> list[tuple[str, str | None, str]]:
    """Pair every media file in one directory with its sidecar.

    Returns [(media_path, sidecar_path_or_None, rule)].
    """
    media = [f for f in files if os.path.splitext(f)[1].lower() in MEDIA_EXT]
    if not media:
        return []
    sidecars = [f for f in files if f.lower().endswith(".json")]
    jset = set(sidecars)
    index: dict[str, dict] = collections.defaultdict(dict)
    for j in sidecars:
        base, cnt = sidecar_base(j)
        index[base][cnt] = j

    def pick(entry: dict, cnt: str | None) -> str:
        return entry.get(cnt) or entry.get(None) or next(iter(entry.values()))

    results = []
    for name in media:
        canon, core, cnt = canonical(name)
        hit = rule = None

        # A - reproduce the truncation rule (covers 99.65%)
        for c in ([cnt] if cnt else []) + [None]:
            cand = expected_sidecar(canon, c)
            if cand in jset:
                hit, rule = cand, "expected"
                break
        # B - older takeouts used a plain <name>.json
        if not hit:
            for cand in (canon + ".json", name + ".json"):
                if cand in jset:
                    hit, rule = cand, "plain"
                    break
        # C - index lookup on the canonical name
        if not hit and canon in index:
            hit, rule = pick(index[canon], cnt), "index"
        # D - sidecar name itself got truncated into the media name
        if not hit:
            cands = [b for b in index if b and canon.startswith(b) and len(b) >= 8]
            if cands:
                best = max(cands, key=len)
                hit, rule = pick(index[best], cnt), "prefix"
        # E - live photo: IMG_1234.MOV borrows IMG_1234.HEIC's sidecar
        if not hit:
            for b in index:
                if os.path.splitext(b)[0] == core:
                    hit, rule = pick(index[b], cnt), "sibling"
                    break

        results.append((os.path.join(dirpath, name),
                        os.path.join(dirpath, hit) if hit else None,
                        rule or "unmatched"))
    return results


def load_sidecar(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict) or "photoTakenTime" not in data:
        return None  # album metadata.json, shared_album_comments.json, etc.
    return data


def title_matches(meta: dict, media_name: str) -> bool:
    title = meta.get("title")
    if not title:
        return True  # nothing to verify against
    canon, core, _ = canonical(media_name)
    return title in (media_name, canon) or os.path.splitext(title)[0] == core


# --------------------------------------------------------------------------
# metadata extraction
# --------------------------------------------------------------------------

def taken_epoch(meta: dict) -> int | None:
    try:
        return int(meta["photoTakenTime"]["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None


def created_epoch(meta: dict) -> int | None:
    try:
        return int(meta["creationTime"]["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None


def local_string(epoch: int, offset: dt.timedelta) -> str:
    return (dt.datetime(1970, 1, 1) + dt.timedelta(seconds=epoch) + offset).strftime(
        "%Y:%m:%d %H:%M:%S"
    )


DATE_RE = re.compile(r"(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?")


def parse_exif_date(value) -> dt.datetime | None:
    """Wall-clock part of an EXIF/QuickTime date; any trailing offset is ignored.

    Rejects the 0000:00:00 00:00:00 placeholder that empty QuickTime atoms carry.
    """
    if value in (None, ""):
        return None
    m = DATE_RE.search(str(value))
    if not m:
        return None
    year, month, day, hour, minute = (int(g) for g in m.groups()[:5])
    second = int(m.group(6) or 0)
    if year < 1900:
        return None
    try:
        return dt.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def geo_from(meta: dict) -> tuple[float, float, float] | None:
    for key in ("geoData", "geoDataExif"):
        geo = meta.get(key) or {}
        lat, lon = geo.get("latitude"), geo.get("longitude")
        if lat is None or lon is None:
            continue
        # Google emits (0,0) for photos with no location
        if abs(lat) < 1e-9 and abs(lon) < 1e-9:
            continue
        return float(lat), float(lon), float(geo.get("altitude") or 0.0)
    return None


def people_from(meta: dict) -> list[str]:
    return [p["name"] for p in meta.get("people", []) if isinstance(p, dict) and p.get("name")]


def upload_time_suspect(meta: dict) -> bool:
    """Google fell back to upload time: bulk/desktop upload with taken == created."""
    origin = next(iter(meta.get("googlePhotosOrigin", {})), "")
    if origin not in ("photosDesktopUploader", "webUpload"):
        return False
    taken, created = taken_epoch(meta), created_epoch(meta)
    return taken is not None and created is not None and abs(created - taken) <= 3600


# --------------------------------------------------------------------------
# filesystem timestamps
# --------------------------------------------------------------------------

def set_file_times(path: str, epoch: int) -> bool:
    """Set modified/accessed and, on Windows, the creation time."""
    ok = True
    try:
        os.utime(path, (epoch, epoch))
    except OSError:
        ok = False
    if sys.platform != "win32":
        return ok

    FILE_WRITE_ATTRIBUTES = 0x100
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    INVALID_HANDLE = ctypes.c_void_p(-1).value

    ticks = int((epoch + 11644473600) * 10_000_000)  # 100ns units since 1601
    ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)

    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = wintypes.HANDLE
    handle = k32.CreateFileW(
        str(path), FILE_WRITE_ATTRIBUTES, 0, None,
        OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    if not handle or handle == INVALID_HANDLE:
        return False
    try:
        if not k32.SetFileTime(handle, ctypes.byref(ft), None, ctypes.byref(ft)):
            ok = False
    finally:
        k32.CloseHandle(handle)
    return ok


# --------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------

READ_TAGS = [
    "FileTypeExtension",
    "DateTimeOriginal", "CreateDate", "MediaCreateDate", "DateTimeDigitized",
    "GPSLatitude", "GPSLongitude", "GPSCoordinates",
    "ImageDescription", "Description", "Subject",
]

Decision = collections.namedtuple(
    "Decision", "media sidecar rule action tags epoch delta_h prior rename_ext"
)


def existing_date(tags: dict, is_video: bool) -> dt.datetime | None:
    """For video, CreateDate is the QuickTime atom (UTC by spec); for stills it's EXIF (local)."""
    order = ["CreateDate", "MediaCreateDate", "DateTimeOriginal"] if is_video else \
            ["DateTimeOriginal", "CreateDate"]
    for key in order:
        parsed = parse_exif_date(tags.get(key))
        if parsed:
            return parsed
    return None


def plan_file(media: str, sidecar: str, rule: str, meta: dict, tags: dict,
              offset: dt.timedelta, conflict_hours: float | None,
              force_json: bool, conflict_time: str = "exif") -> Decision:
    ext = os.path.splitext(media)[1].lower().lstrip(".")
    real = str(tags.get("FileTypeExtension") or "").upper()
    if real:
        is_video = real in VIDEO_TYPES
        xmp_only = real in XMP_ONLY_TYPES
    else:  # unreadable file - fall back to the extension
        is_video = "." + ext in VIDEO_EXT
        xmp_only = "." + ext in XMP_ONLY_TYPES

    # ExifTool won't write a file whose extension contradicts its content; such
    # files get written under a temporary correct-extension name.
    accepted = EXT_FAMILY.get(ext)
    rename_ext = real.lower() if real and accepted and real not in accepted else ""

    epoch = taken_epoch(meta)
    # QuickTime date atoms are UTC by specification; EXIF is local wall-clock.
    # Using the wrong frame here manufactures a spurious offset-sized delta on
    # every video, which would look like a conflict on an untouched file.
    stamp = local_string(epoch, dt.timedelta(0) if is_video else offset)
    target = parse_exif_date(stamp)
    current = existing_date(tags, is_video)

    delta_h = None
    prior = ""
    if current is None:
        action, write_dates = "gap-filled", True
    else:
        delta = abs((current - target).total_seconds())
        delta_h = round(delta / 3600.0, 2)
        if delta <= DATE_TOLERANCE_S:
            action, write_dates = "already-correct", False
        elif force_json:
            action, write_dates, prior = "conflict-overwritten", True, current.strftime("%Y:%m:%d %H:%M:%S")
        elif conflict_hours is not None and delta > conflict_hours * 3600:
            if upload_time_suspect(meta):
                action, write_dates = "suspect-upload-time", False
            else:
                action, write_dates = "conflict-overwritten", True
                prior = current.strftime("%Y:%m:%d %H:%M:%S")
        else:
            action, write_dates = "kept-existing", False

    # On a large conflict Google has the right date but often only a hand-set,
    # shared time (577 files here collapsed onto 8 timestamps). Keeping the
    # camera's own time-of-day fixes the date without flattening shot ordering.
    if action == "conflict-overwritten" and conflict_time == "exif" and current is not None:
        stamp = dt.datetime.combine(target.date(), current.time()).strftime("%Y:%m:%d %H:%M:%S")

    # Filesystem timestamps mirror whatever the file ends up carrying, so
    # Explorer agrees with the embedded metadata in every branch.
    effective = (parse_exif_date(stamp) if write_dates else current) or target
    frame = dt.timedelta(0) if is_video else offset
    epoch = int((effective - frame - dt.datetime(1970, 1, 1)).total_seconds())

    args: list[str] = []
    if write_dates:
        # Stash the value we're about to replace, but never clobber a real one.
        if prior and not tags.get("DateTimeDigitized"):
            args.append(f"-XMP:DateTimeDigitized={prior}")
        if is_video:
            args += [f"-QuickTime:CreateDate={stamp}", f"-QuickTime:ModifyDate={stamp}",
                     f"-QuickTime:TrackCreateDate={stamp}", f"-QuickTime:TrackModifyDate={stamp}",
                     f"-QuickTime:MediaCreateDate={stamp}", f"-QuickTime:MediaModifyDate={stamp}"]
        elif xmp_only:
            args += [f"-XMP:DateTimeOriginal={stamp}", f"-XMP:CreateDate={stamp}"]
        else:
            args += [f"-EXIF:DateTimeOriginal={stamp}", f"-EXIF:CreateDate={stamp}",
                     f"-EXIF:ModifyDate={stamp}"]

    # GPS - only where the file has none
    geo = geo_from(meta)
    if geo and tags.get("GPSLatitude") in (None, "") and tags.get("GPSLongitude") in (None, ""):
        lat, lon, alt = geo
        if is_video:
            sign_lat, sign_lon = ("+" if lat >= 0 else "-"), ("+" if lon >= 0 else "-")
            args.append(f"-QuickTime:GPSCoordinates={sign_lat}{abs(lat):.6f}{sign_lon}{abs(lon):.6f}")
        else:
            args += [f"-GPSLatitude={abs(lat)}", f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
                     f"-GPSLongitude={abs(lon)}", f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}"]
            if alt:
                args += [f"-GPSAltitude={abs(alt)}", f"-GPSAltitudeRef={0 if alt >= 0 else 1}"]

    # description
    desc = (meta.get("description") or "").strip()
    if desc and not (tags.get("ImageDescription") or tags.get("Description")):
        args.append(f"-XMP:Description={desc}")
        if not is_video and not xmp_only:
            args.append(f"-EXIF:ImageDescription={desc}")

    # people
    people = people_from(meta)
    if people and not tags.get("Subject"):
        for person in people:
            # remove-then-add, so a repeat run can't accumulate duplicate entries
            args += [f"-XMP:Subject-={person}", f"-XMP:Subject+={person}",
                     f"-XMP-iptcExt:PersonInImage-={person}",
                     f"-XMP-iptcExt:PersonInImage+={person}"]

    return Decision(media, sidecar, rule, action, args, epoch, delta_h, prior, rename_ext)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

UPDATED_RE = re.compile(r"([1-9]\d*) (?:image|video|files?) files? updated")


def write_one(et: ExifTool, dec: Decision, common: list[str], fix_ext: bool) -> tuple[bool, str]:
    """Apply a decision's tags. Returns (ok, final_path).

    When the extension contradicts the real format, the file is temporarily
    renamed so ExifTool will accept it, then restored (or kept corrected under
    --fix-extensions). The rename is always undone, even on failure.
    """
    if not dec.rename_ext:
        return bool(UPDATED_RE.search(et.execute(*(common + dec.tags + [dec.media])))), dec.media

    stem = os.path.splitext(dec.media)[0]
    temp = f"{stem}.__ettmp__.{dec.rename_ext}"
    final = dec.media
    if fix_ext:
        candidate = f"{stem}.{dec.rename_ext}"
        if not os.path.exists(candidate) or os.path.normcase(candidate) == os.path.normcase(dec.media):
            final = candidate
    try:
        os.replace(dec.media, temp)
    except OSError:
        return False, dec.media
    try:
        ok = bool(UPDATED_RE.search(et.execute(*(common + dec.tags + [temp]))))
    finally:
        try:
            os.replace(temp, final)
        except OSError:  # last resort: put the original name back
            os.replace(temp, dec.media)
            final = dec.media
    return ok, final


def parse_offset(text: str) -> dt.timedelta:
    m = re.fullmatch(r"([+-])(\d{1,2}):?(\d{2})", text.strip())
    if not m:
        raise argparse.ArgumentTypeError("timezone must look like +05:30")
    sign = 1 if m.group(1) == "+" else -1
    return sign * dt.timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))


def parse_conflict(text: str) -> float | None:
    if text.lower() in ("never", "none", "inf"):
        return None  # EXIF always wins; JSON only fills gaps
    return float(text)


def histogram(decisions: list[Decision]) -> None:
    buckets = [
        ("exact match", lambda d: d == 0),
        ("<= 26 h (timezone-shaped)", lambda d: 0 < d <= 26),
        ("26 h - 7 days", lambda d: 26 < d <= 168),
        ("7 - 365 days", lambda d: 168 < d <= 8760),
        ("> 1 year", lambda d: d > 8760),
    ]
    counts = collections.Counter()
    samples: dict[str, list[str]] = collections.defaultdict(list)
    for dec in decisions:
        if dec.delta_h is None:
            continue
        for label, test in buckets:
            if test(dec.delta_h):
                counts[label] += 1
                if len(samples[label]) < 3:
                    samples[label].append(f"{os.path.basename(dec.media)} ({dec.delta_h}h)")
                break
    total = sum(counts.values())
    print("\n--- EXIF vs JSON delta (files that already have a date) ---")
    if not total:
        print("  none")
        return
    for label, _ in buckets:
        n = counts[label]
        if not n:
            continue
        print(f"  {n:6d}  {n / total * 100:5.1f}%  {label}")
        for s in samples[label]:
            print(f"              e.g. {s}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", help="Takeout folder to process recursively")
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    ap.add_argument("--tz", type=parse_offset, default="+05:30",
                    help="local UTC offset for EXIF timestamps (default +05:30)")
    ap.add_argument("--conflict-hours", type=parse_conflict, default=DEFAULT_CONFLICT_HOURS,
                    help="JSON wins when EXIF differs by more than this; "
                         "'never' means EXIF always wins (default 26)")
    ap.add_argument("--force-json", action="store_true",
                    help="JSON always wins, including suspected upload-time fallbacks")
    ap.add_argument("--conflict-time", choices=("exif", "json"), default="exif",
                    help="on a conflict, take the date from JSON but keep the camera's "
                         "time-of-day (exif, default), or use Google's timestamp whole (json)")
    ap.add_argument("--backup", action="store_true", help="keep _original backup files")
    ap.add_argument("--fix-extensions", action="store_true",
                    help="rename files whose extension contradicts their real format "
                         "(e.g. a JPEG named .HEIC becomes .jpg)")
    ap.add_argument("--report", default="takeout_report.csv", help="CSV audit log path")
    ap.add_argument("--yes", action="store_true", help="don't prompt before downloading ExifTool")
    args = ap.parse_args()

    if isinstance(args.tz, str):
        args.tz = parse_offset(args.tz)

    root = os.path.abspath(args.folder)
    if not os.path.isdir(root):
        return print(f"Not a directory: {root}") or 2

    exe = ensure_exiftool(args.yes)

    # ---- scan & pair -----------------------------------------------------
    print(f"Scanning {root} ...")
    pairs: list[tuple[str, str | None, str]] = []
    for n, (dirpath, _, files) in enumerate(os.walk(root), 1):
        pairs.extend(match_directory(dirpath, files))
        sys.stdout.write(f"\r  {n} folders, {len(pairs)} media files")
        sys.stdout.flush()
    print()

    entries, skipped = [], collections.Counter()
    print("Pairing with sidecars ...")
    for n, (media, sidecar, rule) in enumerate(pairs, 1):
        if n % 100 == 0 or n == len(pairs):
            progress(n, len(pairs), "paired")
        if not sidecar:
            skipped["orphan (no sidecar)"] += 1
            continue
        meta = load_sidecar(sidecar)
        if not meta or taken_epoch(meta) is None:
            skipped["sidecar unusable"] += 1
            continue
        if rule in ("index", "prefix", "sibling") and not title_matches(meta, os.path.basename(media)):
            skipped["title mismatch"] += 1
            continue
        entries.append((media, sidecar, rule, meta))
    print(f"  {len(entries)} paired with a usable sidecar")
    for reason, n in skipped.most_common():
        print(f"  {n} skipped: {reason}")
    if not entries:
        return 0

    # ---- read current state ---------------------------------------------
    print("Reading existing metadata (this is the idempotency check) ...")
    decisions: list[Decision] = []
    with ExifTool(exe) as et:
        for i in range(0, len(entries), 400):
            chunk = entries[i:i + 400]
            tagmap = et.read_tags([e[0] for e in chunk], READ_TAGS)
            for media, sidecar, rule, meta in chunk:
                tags = tagmap.get(os.path.normcase(os.path.abspath(media)), {})
                decisions.append(plan_file(media, sidecar, rule, meta, tags, args.tz,
                                           args.conflict_hours, args.force_json,
                                           args.conflict_time))
            progress(min(i + 400, len(entries)), len(entries), "files read")

        histogram(decisions)

        summary = collections.Counter(d.action for d in decisions)
        needs_write = [d for d in decisions if d.tags]
        print("\n--- planned actions ---")
        for action, n in summary.most_common():
            print(f"  {n:6d}  {action}")
        print(f"  {len(needs_write)} files need embedded-metadata writes")
        print(f"  {len(decisions)} files will have filesystem timestamps set")
        mismatched = collections.Counter(
            f"{os.path.splitext(d.media)[1].lower()} is really .{d.rename_ext}"
            for d in decisions if d.rename_ext
        )
        if mismatched:
            total_mm = sum(mismatched.values())
            print(f"\n  {total_mm} files have an extension that contradicts their content "
                  f"(handled via temporary rename):")
            for label, n in mismatched.most_common():
                print(f"    {n:6d}  {label}")

        # ---- write -------------------------------------------------------
        if args.apply:
            print("\nWriting ...")
            common = ["-P", "-m", "-charset", "filename=utf8"]
            if not args.backup:
                common.append("-overwrite_original")
            failures = 0
            renamed: dict[str, str] = {}
            for n, dec in enumerate(needs_write, 1):
                ok, final = write_one(et, dec, common, args.fix_extensions)
                if not ok:
                    failures += 1
                if final != dec.media:
                    renamed[dec.media] = final
                if n % 10 == 0 or n == len(needs_write):
                    progress(n, len(needs_write), "metadata written")

            # Files that needed no tag write can still be misnamed; rename those too
            # so --fix-extensions is consistent across the whole library.
            if args.fix_extensions:
                for dec in decisions:
                    if not dec.rename_ext or dec.media in renamed:
                        continue
                    candidate = f"{os.path.splitext(dec.media)[0]}.{dec.rename_ext}"
                    if os.path.exists(candidate):
                        continue
                    try:
                        os.replace(dec.media, candidate)
                        renamed[dec.media] = candidate
                    except OSError:
                        pass

            print("Setting filesystem timestamps ...")
            ts_failures = 0
            for n, dec in enumerate(decisions, 1):
                if not set_file_times(renamed.get(dec.media, dec.media), dec.epoch):
                    ts_failures += 1
                if n % 50 == 0 or n == len(decisions):
                    progress(n, len(decisions), "timestamps set")
            if renamed:
                print(f"  {len(renamed)} files renamed to their true extension")

            print(f"  metadata write failures: {failures}")
            print(f"  timestamp failures: {ts_failures}")
        else:
            print("\nDry run - nothing written. Re-run with --apply to write.")

    # ---- report ----------------------------------------------------------
    report = os.path.abspath(args.report)
    with open(report, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["media", "sidecar", "match_rule", "action", "delta_hours",
                    "prior_value", "taken_local", "tags_written", "real_format"])
        for d in decisions:
            w.writerow([d.media, os.path.basename(d.sidecar or ""), d.rule, d.action,
                        "" if d.delta_h is None else d.delta_h, d.prior,
                        local_string(d.epoch, args.tz), len(d.tags), d.rename_ext])
    print(f"\nReport: {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
