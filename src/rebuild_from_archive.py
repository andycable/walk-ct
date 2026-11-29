r"""Rebuild the monthly activity parquets after extracting a new Strava archive.

Run by hand, once the new archive is unzipped to C:\export_55533644:

    python src\rebuild_from_archive.py

The previous archive date comes from strava_archive_date.txt; the new one is
the modified time of the extracted activities.csv (the day it was unzipped).
Every month from the previous date's month through the new date's month is
rebuilt from the archive plus the hand-made GPX files in src/gpx, and nothing
else: Downloads is ignored, so delete the GPX files the archive now covers.
Earlier months keep their saved parquet. Then the 4- and 5-decimal files are
regenerated. The new date is written last, so a failed run can be rerun.
"""
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from summarize_current_month import (
    METADATA_CSV, STRAVA_EXPORT_DIR, load_activity_metadata, output_path,
    parse_fit_gz, parse_gpx, write_month,
)

SRC = Path(__file__).parent
DATE_FILE = SRC / "strava_archive_date.txt"
REPO_GPX_DIR = SRC / "gpx"


def month_key(d):
    return (d.year, d.month)


previous = datetime.strptime(DATE_FILE.read_text().strip(), "%Y-%m-%d").date()
new = datetime.fromtimestamp(METADATA_CSV.stat().st_mtime).date()
if new <= previous:
    sys.exit(f"Archive date {new} is not newer than {previous} in {DATE_FILE.name}; "
             "extract the new archive first.")

months = []
y, m = month_key(previous)
while (y, m) <= month_key(new):
    months.append((y, m))
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
print(f"Archive {previous} -> {new}: rebuilding "
      + ", ".join(f"{y}-{m:02d}" for y, m in months))

metadata = load_activity_metadata(METADATA_CSV)
points_by_month = {key: [] for key in months}


def add(points, name):
    if not points:
        return
    key = month_key(datetime.strptime(str(points[0]["activity_date"])[:10], "%Y-%m-%d"))
    if key in points_by_month:
        points_by_month[key].extend(points)
        print(f"  {name}: {len(points)} points ({key[0]}-{key[1]:02d})")


for path in sorted(STRAVA_EXPORT_DIR.iterdir()):
    try:
        file_id = int(path.name.split(".")[0])
    except ValueError:
        continue
    meta = metadata.get(file_id, {})
    # Skip files whose metadata already dates them outside the window, so
    # the whole archive is not parsed for two months of walking.
    if meta.get("date") and month_key(meta["date"]) not in points_by_month:
        continue
    activity_id = meta.get("activity_id", file_id)
    if path.name.endswith(".gpx"):
        add(parse_gpx(path, activity_id, metadata), path.name)
    elif path.name.endswith(".fit.gz"):
        add(parse_fit_gz(path, activity_id, metadata), path.name)

for path in sorted(REPO_GPX_DIR.glob("*.gpx")):
    add(parse_gpx(path, None, {}), path.name)

for year, month in months:
    if points_by_month[(year, month)]:
        write_month(points_by_month[(year, month)], year, month)
    elif output_path(year, month).exists():
        output_path(year, month).unlink()
        for precision in (4, 5):
            (SRC.parent / "data" / f"lat_long.{precision}.{year}_{month:02d}.parquet").unlink(missing_ok=True)
        print(f"  {year}-{month:02d}: no activities in the archive, removed its old files")
    else:
        print(f"  {year}-{month:02d}: no activities in the archive")

sys.stdout.flush()  # keep this script's lines ahead of the child's output
subprocess.run([sys.executable, str(SRC / "generate_4decimal_files.py")],
               cwd=SRC.parent, check=True)

DATE_FILE.write_text(f"{new:%Y-%m-%d}\n", encoding="ascii")
print(f"Saved {DATE_FILE.name}: {new}")
