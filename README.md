# Google Photos Takeout — metadata restore

Restores capture dates, GPS, descriptions and people tags from Takeout's JSON
sidecars back into the media files themselves, so any photo manager sorts them
correctly.

```bash
python process.py "D:\path\to\takeout"                    # dry run (default)
python process.py "D:\path\to\takeout" --apply            # write
```

ExifTool is downloaded automatically into `vendor/` on first run — nothing to
install.

## Options

| flag | meaning |
|---|---|
| `--apply` | actually write; without it nothing is touched |
| `--tz +05:30` | local UTC offset for EXIF timestamps |
| `--conflict-hours 26` | JSON wins when EXIF differs by more than this; `never` = EXIF always wins |
| `--conflict-time exif` | on a conflict use JSON's date but keep the camera's time-of-day (`json` = take Google's timestamp whole) |
| `--fix-extensions` | rename files whose extension contradicts their real format |
| `--force-json` | JSON always wins, including suspected upload-time fallbacks |
| `--backup` | keep ExifTool `_original` copies |
| `--report FILE` | CSV audit log (default `takeout_report.csv`) |

## How it decides

Dates are resolved in three tiers, reported separately in the CSV:

| EXIF vs JSON | action |
|---|---|
| no date in the file | `gap-filled` — write JSON |
| within 26 h | `kept-existing` — EXIF wins; that range is timezone-shaped, and EXIF carries the true local offset |
| beyond 26 h | `conflict-overwritten` — JSON's date wins (no real UTC offset exceeds 26 h, so it isn't a timezone artifact) |

The prior value is saved to `XMP:DateTimeDigitized` and logged to the CSV before
being replaced.

**Idempotent.** The read pass *is* the "already processed?" check, so re-running
is safe and writes nothing. Note the comparison is against the timezone-converted
value, not the raw JSON — a processed file holds local time while the sidecar
holds a UTC epoch.

## Gotchas this handles

- Sidecar filenames are truncated to 51 characters, chopping
  `.supplemental-metadata` into 20+ variants; the script reproduces Google's
  truncation rather than pattern-matching the suffix.
- `-edited` files and `(1)` duplicate counters share the base file's sidecar.
- Live photos (`IMG_1234.MOV`) borrow the still's sidecar.
- QuickTime stores dates in **UTC**, EXIF in **local time** — comparing them in
  one frame fabricates an offset-sized delta on every video.
- Takeout often transcodes a file but keeps the old extension (a JPEG named
  `.HEIC`). ExifTool refuses to write those, so they are written under a
  temporary correct-extension name.
- Do not pass `-q` to ExifTool in `-stay_open` mode: it suppresses the `{ready}`
  marker and the reader blocks forever.
