#!/usr/bin/env python3
"""Copy photo folders into one flat list of month folders, dropping duplicates.

    <dest>/2016_10_oct/IMG_20161012_200053.jpg

HEIC photos are converted to best-quality JPEG (all metadata, orientation and
colour profile carried over); JPEGs that Takeout mislabelled .HEIC are just
copied under .jpg. Every file's modified time is set to its capture time, and
copies of files with no embedded date get one from the sidecar.

Originals are never modified, moved or deleted: the de-duplicated library is
built as a copy, and every copy is verified (hash for copies, size and date
for conversions). Delete the source yourself once you've checked the result.

Dry run by default; pass --apply to copy. Safe to interrupt and re-run: files
already copied and verified are skipped, and hashes are cached.
"""

from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys

import process as takeout  # sidecar matching, ExifTool wrapper, date parsing

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
STILL_EXT = takeout.MEDIA_EXT - takeout.VIDEO_EXT
READ_TAGS = ["FileTypeExtension", "DateTimeOriginal", "CreateDate", "MediaCreateDate"]
MAX_CONSECUTIVE_IO_ERRORS = 5  # more than this in a row = the drive went away


class DriveLost(Exception):
    pass


class IOGuard:
    """Count consecutive read/write failures; abort once the drive looks gone."""

    def __init__(self):
        self.streak = 0
        self.failed: list[tuple[str, str]] = []

    def ok(self):
        self.streak = 0

    def fail(self, path: str, exc: Exception):
        self.streak += 1
        self.failed.append((path, str(exc)))
        if self.streak >= MAX_CONSECUTIVE_IO_ERRORS:
            raise DriveLost(f"{self.streak} I/O errors in a row (last: {path}: {exc})")


# --------------------------------------------------------------------------
# hashing (cached, so a re-run after a disconnect doesn't re-read 20 GB)
# --------------------------------------------------------------------------

def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


class HashCache:
    def __init__(self, path: str):
        self.path = path
        self.data: dict[str, list] = {}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    self.data = json.load(fh)
            except Exception:
                self.data = {}
        self.dirty = 0

    def get(self, path: str) -> str:
        st = os.stat(path)
        key = [st.st_size, int(st.st_mtime)]
        hit = self.data.get(path)
        if hit and hit[:2] == key:
            return hit[2]
        digest = sha256(path)
        self.data[path] = key + [digest]
        self.dirty += 1
        if self.dirty >= 200:
            self.save()
        return digest

    # Hash of the picture/video data alone, ignoring metadata. Two copies that
    # differ only in their tags (e.g. people listed in another order) match here.
    # Stored as a 4th field; "" means ExifTool can't hash that format.
    def get_pixels(self, path: str) -> str | None:
        hit = self.data.get(path)
        return hit[3] if hit and len(hit) > 3 else None

    def set_pixels(self, path: str, value: str):
        hit = self.data.get(path)
        if hit:
            self.data[path] = hit[:3] + [value]
            self.dirty += 1
            if self.dirty >= 200:
                self.save()

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh)
        os.replace(tmp, self.path)
        self.dirty = 0


# --------------------------------------------------------------------------
# capture date
# --------------------------------------------------------------------------

def capture_date(tags: dict, meta: dict | None, mtime: float,
                 tz: dt.timedelta) -> tuple[dt.datetime, str]:
    """Local capture time and where it came from.

    Embedded date first (it carries the camera's real local time); QuickTime
    dates are UTC, so videos are shifted by --tz. Then the sidecar, then mtime.
    """
    real = str(tags.get("FileTypeExtension") or "").upper()
    is_video = real in takeout.VIDEO_TYPES
    embedded = takeout.existing_date(tags, is_video)
    if embedded:
        return (embedded + tz if is_video else embedded), "embedded"
    if meta and takeout.taken_epoch(meta) is not None:
        utc = dt.datetime(1970, 1, 1) + dt.timedelta(seconds=takeout.taken_epoch(meta))
        return utc + tz, "sidecar"
    return dt.datetime(1970, 1, 1) + dt.timedelta(seconds=int(mtime)) + tz, "file-mtime"


def month_dir(when: dt.datetime) -> str:
    """One flat level of folders that sorts by date: 2026_01_jan, 2026_02_feb, ..."""
    return f"{when.year:04d}_{when.month:02d}_{MONTHS[when.month - 1].lower()}"


# --------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------

Item = collections.namedtuple("Item", "src size digest when date_source real pixels")


KNOWN_TYPES = set().union(*takeout.EXT_FAMILY.values()) | takeout.VIDEO_TYPES


def output_ext(it: Item, heic_to_jpeg: bool) -> tuple[str, str]:
    """-> (extension for the copy, how it is produced: copy | convert)."""
    ext = os.path.splitext(it.src)[1]
    real = it.real.upper()
    if real not in KNOWN_TYPES:
        return "", "unrecognised"  # corrupt, truncated, or not a photo/video at all
    if real in ("HEIC", "HEIF"):
        return (".jpg", "convert") if heic_to_jpeg else (ext, "copy")
    family = takeout.EXT_FAMILY.get(ext.lower().lstrip("."))
    if real and family and real not in family:
        # Takeout's mislabelled files (a JPEG named .HEIC): just name them right
        return "." + real.lower(), "copy"
    return ext, "copy"


def keeper_rank(path: str) -> tuple:
    """Which identical copy to keep: prefer a named album over 'Photos from YYYY',
    then the shortest, then alphabetical - only affects the filename kept."""
    top = path.split(os.sep)
    in_year_bucket = any(p.startswith("Photos from ") for p in top)
    return (in_year_bucket, len(os.path.basename(path)), path)


def build_plan(roots: list[str], dest: str, exe: str, tz: dt.timedelta, exclude: set[str],
               cache: HashCache, guard: IOGuard, heic_to_jpeg: bool):
    dest_abs = os.path.normcase(os.path.abspath(dest))

    # ---- scan + sidecars (all sources; duplicates are found across them) --
    found: list[tuple[str, str | None]] = []
    for root in roots:
        print(f"Scanning {root} ...")
        before, excluded = len(found), 0
        for dirpath, dirnames, files in os.walk(root):
            rel_top = os.path.relpath(dirpath, root).split(os.sep)[0]
            here = os.path.normcase(os.path.abspath(dirpath))
            if here == dest_abs or here.startswith(dest_abs + os.sep):
                dirnames[:] = []
                continue
            if rel_top in exclude:
                excluded += sum(os.path.splitext(f)[1].lower() in takeout.MEDIA_EXT for f in files)
                continue
            for media, sidecar, _ in takeout.match_directory(dirpath, files):
                found.append((media, sidecar))
        print(f"  {len(found) - before} media files"
              + (f", {excluded} in excluded folders" if excluded else ""))
    if len(roots) > 1:
        print(f"  {len(found)} media files in total")

    # ---- dates ----------------------------------------------------------
    print("Reading capture dates ...")
    tagmap: dict[str, dict] = {}
    with takeout.ExifTool(exe) as et:
        for i in range(0, len(found), 400):
            chunk = [m for m, _ in found[i:i + 400]]
            tagmap.update(et.read_tags(chunk, READ_TAGS))
            takeout.progress(min(i + 400, len(found)), len(found), "files")

    # ---- hash -----------------------------------------------------------
    print("Hashing (finds exact duplicates; cached for re-runs) ...")
    items: list[Item] = []
    for n, (media, sidecar) in enumerate(found, 1):
        try:
            st = os.stat(media)
            digest = cache.get(media)
            guard.ok()
        except OSError as exc:
            guard.fail(media, exc)
            continue
        meta = takeout.load_sidecar(sidecar) if sidecar else None
        tags = tagmap.get(os.path.normcase(os.path.abspath(media)), {})
        when, source = capture_date(tags, meta, st.st_mtime, tz)
        real = str(tags.get("FileTypeExtension") or "")
        items.append(Item(media, st.st_size, digest, when, source, real, ""))
        if n % 25 == 0 or n == len(found):
            takeout.progress(n, len(found), "hashed")
    cache.save()

    # ---- image-data hash ------------------------------------------------
    todo = [it.src for it in items if cache.get_pixels(it.src) is None]
    if todo:
        print("Hashing image data only (finds copies whose metadata differs) ...")
        with takeout.ExifTool(exe) as et:
            for i in range(0, len(todo), 50):
                chunk = todo[i:i + 50]
                raw = et.execute("-j", "-m", "-charset", "filename=utf8",
                                 "-api", "ImageHashType=SHA256", "-ImageDataHash", *chunk)
                start, end = raw.find("["), raw.rfind("]")
                try:
                    recs = json.loads(raw[start:end + 1]) if start != -1 and end > start else []
                except json.JSONDecodeError:
                    recs = []
                got = {os.path.normcase(os.path.abspath(r["SourceFile"])): r.get("ImageDataHash", "")
                       for r in recs}
                for p in chunk:
                    value = got.get(os.path.normcase(os.path.abspath(p)))
                    if value is not None:  # missing = read failed; retry next run
                        cache.set_pixels(p, str(value))
                takeout.progress(min(i + 50, len(todo)), len(todo), "files")
        cache.save()
    items = [it._replace(pixels=cache.get_pixels(it.src) or "") for it in items]

    # Live photos: a .MOV goes in the same month folder as its still.
    by_stem = {}
    for it in items:
        stem, ext = os.path.splitext(it.src)
        if ext.lower() in STILL_EXT:
            by_stem.setdefault(stem.lower(), it)
    items = [
        it._replace(when=by_stem[os.path.splitext(it.src)[0].lower()].when)
        if os.path.splitext(it.src)[1].lower() in takeout.VIDEO_EXT
        and os.path.splitext(it.src)[0].lower() in by_stem else it
        for it in items
    ]

    # ---- de-duplicate ---------------------------------------------------
    # Same image data = same photo, even if the tags differ; formats ExifTool
    # can't hash fall back to the whole-file hash.
    groups: dict[str, list[Item]] = collections.defaultdict(list)
    for it in items:
        groups["px:" + it.pixels if it.pixels else "file:" + it.digest].append(it)

    plan = []  # (item, dest_path or "", status, kept_copy_of)
    used: dict[str, str] = {}  # lowercased dest path -> group key
    for digest, group in sorted(groups.items(), key=lambda g: min(i.src for i in g[1])):
        group.sort(key=lambda it: keeper_rank(it.src))
        keep = group[0]
        # earliest date any copy reports - copies only differ if a sidecar differed
        when = min(it.when for it in group)
        folder = os.path.join(dest, month_dir(when))
        stem = os.path.splitext(os.path.basename(keep.src))[0]
        ext, how = output_ext(keep, heic_to_jpeg)
        if how == "unrecognised":
            plan.extend((it, "", "unrecognised", "") for it in group)
            continue
        target, k = os.path.join(folder, stem + ext), 1
        while used.get(target.lower(), digest) != digest:
            k += 1
            target = os.path.join(folder, f"{stem} ({k}){ext}")
        used[target.lower()] = digest
        plan.append((keep._replace(when=when), target, how, ""))
        for dup in group[1:]:
            plan.append((dup, "", "duplicate", keep.src))
    return plan


# --------------------------------------------------------------------------
# copying
# --------------------------------------------------------------------------

def heic_layout(src: str) -> tuple[list[str], int, int]:
    """ffmpeg arguments that rebuild the full HEIC image, plus its width/height.

    iPhone HEICs are a grid of 512px HEVC tiles. Ubuntu's ffmpeg decodes the
    tiles but doesn't stitch them, so the grid from the file is rebuilt with
    xstack and cropped to the real size.
    """
    out = subprocess.run(["ffprobe", "-v", "error", "-show_stream_groups", "-show_streams",
                          "-of", "json", src], capture_output=True, text=True, check=True)
    info = json.loads(out.stdout)
    grid = next((g for g in info.get("stream_groups", []) if g.get("type") == "Tile Grid"), None)
    if grid:
        comp = grid["components"][0]
        tiles = comp["subcomponents"]
        w, h = comp["width"], comp["height"]
        inputs = "".join(f"[0:{t['stream_index']}]" for t in tiles)
        layout = "|".join(f"{t['tile_horizontal_offset']}_{t['tile_vertical_offset']}" for t in tiles)
        x, y = comp.get("horizontal_offset", 0), comp.get("vertical_offset", 0)
        if len(tiles) == 1:
            fc = f"{inputs}crop={w}:{h}:{x}:{y},format=yuvj444p"
        else:
            fc = (f"{inputs}xstack=inputs={len(tiles)}:layout={layout},"
                  f"crop={w}:{h}:{x}:{y},format=yuvj444p")
        return ["-filter_complex", fc], w, h
    # single-image HEIC: the primary image is the largest stream (others are thumbnails)
    best = max((s for s in info["streams"] if s.get("codec_type") == "video"),
               key=lambda s: s.get("width", 0) * s.get("height", 0))
    return ["-map", f"0:{best['index']}", "-pix_fmt", "yuvj444p"], best["width"], best["height"]


def convert_heic(et: takeout.ExifTool, src: str, part: str) -> None:
    """HEIC -> highest-quality JPEG (q1, no chroma subsampling) with all metadata.

    Pixels are left as stored and the EXIF Orientation tag is carried over, so
    viewers rotate it exactly as they did the HEIC. The ICC profile is copied
    too: iPhone photos are Display P3 and look washed out without it.
    """
    args, w, h = heic_layout(src)
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, *args, "-frames:v", "1",
                        "-update", "1", "-q:v", "1", "-qmin", "1", part],
                       capture_output=True, text=True)
    if r.returncode != 0 or not os.path.isfile(part):
        raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[:200]}")
    res = et.execute("-overwrite_original", "-m", "-charset", "filename=utf8",
                     "-tagsFromFile", src, "-all:all", "-ICC_Profile", "-unsafe", part)
    if not takeout.UPDATED_RE.search(res):
        raise RuntimeError("could not copy metadata into the JPEG")
    got = et.read_tags([part], ["ImageWidth", "ImageHeight", "DateTimeOriginal"])
    tags = next(iter(got.values()), {})
    if (tags.get("ImageWidth"), tags.get("ImageHeight")) != (w, h):
        raise RuntimeError(f"converted size {tags.get('ImageWidth')}x{tags.get('ImageHeight')} != {w}x{h}")
    src_dto = next(iter(et.read_tags([src], ["DateTimeOriginal"]).values()), {}).get("DateTimeOriginal")
    if src_dto and tags.get("DateTimeOriginal") != src_dto:
        raise RuntimeError("capture date did not survive conversion")


def write_date(et: takeout.ExifTool, path: str, real: str, when: dt.datetime,
               tz: dt.timedelta) -> None:
    """Embed the capture date in a copy whose original had none."""
    real = real.upper()
    if real in takeout.VIDEO_TYPES:
        stamp = (when - tz).strftime("%Y:%m:%d %H:%M:%S")  # QuickTime is UTC
        tags = [f"-QuickTime:{t}={stamp}" for t in
                ("CreateDate", "ModifyDate", "TrackCreateDate", "MediaCreateDate")]
    elif real in takeout.XMP_ONLY_TYPES:
        stamp = when.strftime("%Y:%m:%d %H:%M:%S")
        tags = [f"-XMP:DateTimeOriginal={stamp}", f"-XMP:CreateDate={stamp}"]
    else:
        stamp = when.strftime("%Y:%m:%d %H:%M:%S")
        tags = [f"-EXIF:DateTimeOriginal={stamp}", f"-EXIF:CreateDate={stamp}"]
    et.execute("-overwrite_original", "-m", "-charset", "filename=utf8", *tags, path)


def produce(et: takeout.ExifTool, it: Item, target: str, how: str,
            tz: dt.timedelta) -> str:
    """Build one file of the new library. Returns what happened.

    Everything happens on a temporary name and is renamed into place only once
    finished and verified, so an existing target always means 'done'.
    """
    if os.path.exists(target):
        return "already-there"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    stem, ext = os.path.splitext(target)
    part = f"{stem}.part{ext}"  # keeps the real extension so ExifTool will write it
    try:
        if how == "convert":
            convert_heic(et, it.src, part)
            result = "converted"
        else:
            shutil.copyfile(it.src, part)
            with open(part, "rb") as fh:
                os.fsync(fh.fileno())
            if sha256(part) != it.digest:
                raise RuntimeError("copy does not match original (hash mismatch)")
            result = "copied"
        if it.date_source != "embedded":
            write_date(et, part, "JPG" if how == "convert" else it.real, it.when, tz)
            result += "+date-written"
        # file modified time = capture time, so file browsers sort correctly too
        epoch = (it.when - tz - dt.datetime(1970, 1, 1)).total_seconds()
        os.utime(part, (epoch, epoch))
        os.replace(part, target)
        return result
    except BaseException:
        if os.path.exists(part):
            os.remove(part)
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sources", nargs="+", metavar="SOURCE",
                    help="one or more folders to read (never modified)")
    ap.add_argument("-o", "--output", required=True,
                    help="new folder for the month-folder library")
    ap.add_argument("--apply", action="store_true", help="actually copy (default: dry run)")
    ap.add_argument("--tz", type=takeout.parse_offset, default="+05:30",
                    help="local UTC offset, used for videos and sidecar dates (default +05:30)")
    ap.add_argument("--exclude", action="append", default=[], metavar="FOLDER",
                    help="top-level folder to leave out, e.g. 'Medicines' (repeatable)")
    ap.add_argument("--keep-heic", action="store_true",
                    help="copy HEIC as-is instead of converting to best-quality JPEG")
    ap.add_argument("--report", default=None,
                    help="CSV log path (default: _organize_report.csv in the output folder "
                         "with --apply, organize_plan.csv here for a dry run)")
    ap.add_argument("--cache", default="organize_hashes.json", help="hash cache path")
    args = ap.parse_args()
    if isinstance(args.tz, str):
        args.tz = takeout.parse_offset(args.tz)

    dest = os.path.abspath(args.output)
    roots = []
    for src in args.sources:
        root = os.path.abspath(src)
        if not os.path.isdir(root):
            return print(f"Not a directory: {root}") or 2
        if root == dest or root.startswith(dest + os.sep):
            return print(f"The output folder must not contain a source: {root}") or 2
        if root not in roots:
            roots.append(root)
    for a in roots:
        for b in roots:
            if a != b and b.startswith(a + os.sep):
                return print(f"{b} is inside {a}: give only one of them") or 2

    exe = takeout.find_exiftool()
    if not exe:
        return print("ExifTool not found on PATH") or 2

    cache = HashCache(os.path.abspath(args.cache))
    guard = IOGuard()
    results: dict[str, str] = {}
    plan: list = []
    try:
        plan = build_plan(roots, dest, exe, args.tz, set(args.exclude), cache, guard,
                          not args.keep_heic)

        copies = [p for p in plan if p[2] in ("copy", "convert")]
        for it, _, status, _ in plan:
            if status == "unrecognised":
                results[it.src] = (f"error: not a readable photo/video "
                                   f"(detected type: {it.real or 'unknown'}) - not copied")
        bad = sum(1 for p in plan if p[2] == "unrecognised")
        if bad:
            print(f"  {bad} files are not readable photos/videos and are not copied "
                  "(listed in the error log)")
        dups = [p for p in plan if p[2] == "duplicate"]
        dup_bytes = sum(p[0].size for p in dups)
        print("\n--- plan ---")
        print(f"  {len(copies):6d}  unique files to copy ({sum(p[0].size for p in copies) / 1e9:.1f} GB)")
        print(f"  {len(dups):6d}  duplicates left out (identical image data, {dup_bytes / 1e9:.1f} GB)")
        src_counts = collections.Counter(p[0].date_source for p in copies)
        for s, n in src_counts.most_common():
            print(f"          {n:6d} dated from {s}")
        months = collections.Counter(os.path.relpath(os.path.dirname(p[1]), dest) for p in copies)
        years = collections.Counter(m[:4] for m in months)
        print(f"  {len(months)} month folders across {len(years)} years: "
              + ", ".join(f"{y} ({sum(n for m, n in months.items() if m.startswith(y))})"
                          for y in sorted(years)))
        converts = sum(1 for p in copies if p[2] == "convert")
        if converts:
            print(f"  {converts:6d}  HEIC photos to convert to JPEG (quality 100%, 4:4:4)")
        fixed_ext = sum(1 for p in copies if p[2] == "copy"
                        and os.path.splitext(p[1])[1] != os.path.splitext(p[0].src)[1])
        if fixed_ext:
            print(f"  {fixed_ext:6d}  mislabelled files copied under their true extension")
        suffixed = sum(1 for p in copies if os.path.splitext(os.path.basename(p[1]))[0]
                       != os.path.splitext(os.path.basename(p[0].src))[0])
        if suffixed:
            print(f"  {suffixed:6d}  files get a ' (2)' suffix (same name, different photo, same month)")
        no_date = sum(1 for p in copies if p[0].date_source != "embedded")
        if no_date:
            print(f"  {no_date:6d}  copies get their capture date embedded (original had none)")
        if guard.failed:
            print(f"  {len(guard.failed)} files could not be read and are NOT in the plan")

        if args.apply:
            free = shutil.disk_usage(os.path.dirname(dest) or ".").free
            need = sum(p[0].size for p in copies)
            if need > free:
                return print(f"Not enough space: need {need / 1e9:.1f} GB, have {free / 1e9:.1f} GB") or 2
            print("\nCopying / converting (each result is verified) ...")
            with takeout.ExifTool(exe) as et:
                for n, (it, target, how, _) in enumerate(copies, 1):
                    try:
                        results[it.src] = produce(et, it, target, how, args.tz)
                        guard.ok()
                    except OSError as exc:
                        results[it.src] = f"error: {exc}"
                        guard.fail(it.src, exc)
                    except (RuntimeError, subprocess.CalledProcessError, KeyError,
                            StopIteration, ValueError) as exc:
                        results[it.src] = f"error: {exc}"
                    if n % 10 == 0 or n == len(copies):
                        takeout.progress(n, len(copies), "done")
            status = collections.Counter(r if not r.startswith("error") else "error"
                                         for r in results.values())
            for s, n in status.most_common():
                print(f"  {n:6d}  {s}")
        else:
            print("\nDry run - nothing copied. Re-run with --apply to copy.")
        code = 1 if any(r.startswith("error") for r in results.values()) else 0
    except DriveLost as exc:
        print(f"\n\nSTOPPED: the drive seems to have disconnected.\n  {exc}\n"
              "Reconnect it and re-run the same command; finished work is kept.")
        code = 3
    finally:
        cache.save()

    write_logs(plan, results, guard, args.report or (
        os.path.join(dest, "_organize_report.csv") if args.apply else "organize_plan.csv"))
    return code


LOG_HEADER = ["source", "status", "destination", "duplicate_of", "capture_local",
              "date_source", "bytes", "sha256", "result"]


def write_logs(plan, results: dict[str, str], guard: IOGuard, report: str) -> None:
    """Full report, plus a separate list of every file that failed.

    Errors are retried simply by running the same command again: finished
    files are skipped, so only the failed ones are attempted.
    """
    rows = [[it.src, status, target, of, it.when.strftime("%Y-%m-%d %H:%M:%S"),
             it.date_source, it.size, it.digest, results.get(it.src, "")]
            for it, target, status, of in plan]
    rows += [[path, "unreadable", "", "", "", "", "", "", f"error: {err}"]
             for path, err in guard.failed]
    errors = [r for r in rows if r[-1].startswith("error")]

    def dump(path: str, body: list) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(LOG_HEADER)
            w.writerows(body)
        return os.path.abspath(path)

    err_path = os.path.join(os.path.dirname(os.path.abspath(report)), "_organize_errors.csv")
    for rep, errp in ((report, err_path),
                      ("organize_report.csv", "organize_errors.csv")):  # drive gone: save locally
        try:
            print(f"\nReport: {dump(rep, rows)}")
            if errors:
                print(f"Errors ({len(errors)}): {dump(errp, errors)}")
            elif os.path.exists(errp):
                os.remove(errp)  # a clean re-run clears the old error list
            return
        except OSError as exc:
            print(f"\nCould not write the log to {rep}: {exc}")


if __name__ == "__main__":
    sys.exit(main())
