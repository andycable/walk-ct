"""Save the date the Strava archive in C:\\export_55533644 was extracted.

The extracted files keep the time they were unzipped, so activities.csv's
modified time is the extraction date. Writes it as YYYY-MM-DD to
strava_archive_date.txt next to this script. Rerun after extracting a new
archive.
"""
from datetime import datetime
from pathlib import Path

METADATA_CSV = Path(r"C:\export_55533644\activities.csv")
OUT = Path(__file__).with_name("strava_archive_date.txt")

date = datetime.fromtimestamp(METADATA_CSV.stat().st_mtime).strftime("%Y-%m-%d")
OUT.write_text(date + "\n", encoding="ascii")
print(f"Saved {OUT.name}: {date}")
