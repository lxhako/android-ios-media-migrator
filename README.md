# Android iOS Media Migrator

Windows desktop exporter for Android photos and videos. No iPhone connection needed. All operations on Android are read-only.

## Setup

- Python and `python -m pip install -r requirements.txt`
- Android platform-tools in `tools/platform-tools/`
- ExifTool in `tools/exiftool/`, executable named `exiftool.exe` with its support files
- USB debugging enabled and computer authorized on Android
- Run `python main.py`

## Workflow

1. Scan Android. The scanner inventories accessible shared media and measures file sizes.
2. Expand the category tree, search folders and select the desired albums. Searching only hides rows, it does not deselect them.
3. Choose a destination with sufficient disk space. The selection summary includes the fresh-export size and available disk capacity.
4. Keep separate iPhone-ready copies enabled to recover missing dates.
5. Export. ADB pulls batches of files and falls back to individual pulls if necessary. Every original is checked against the Android SHA-256 digest and size.
6. Review the dated CSV report and test prepared media on the iPhone before a full migration.

## Output

- `Samsung_Media/originals/`: verified original bytes and historical Android modification times.
- `Samsung_Media/iPhone_Ready/`: separate prepared copies preserving recognized capture metadata or attempting estimated date recovery.
- `Samsung_Media/media_report_*.csv`: per-run source paths, dates, source of dates, duplicate references and status.

Existing originals are reverified, not overwritten. Prepared copies can be regenerated. Duplicate files are reported within each selected export but never deleted. Stop requests are honored between files/batches; an active ADB or ExifTool operation may need to finish first. Completed originals remain available on restart.

## Limitations

- Date recovery uses recognized embedded dates, filename dates and Android modification times. An estimated date is not necessarily the actual camera capture or message date.
- Unsupported media types are retained and reported. Apple Photos recognition of metadata, codecs and album organization depends on the eventual import method.
- Hidden directories, protected app storage and common caches/stickers are excluded. Cloud-only photos and Secure Folder are not scanned.
- The storage estimate is approximate and does not include every filesystem overhead or metadata growth.
- Effective copy speed includes verification and metadata processing. ETA is approximate.
- No native iOS import is included.
- The first version successfully exported six Messenger JPEGs on the user's Samsung. The new batch exporter and other media formats require device testing.

## Checks

`python -m py_compile main.py bulk.py`

`python -m unittest discover -s tests -v`

Never commit private photos, reports, tools or backups. Default local exports are ignored by Git.
