# Apto

This script enforces NAS media files compliance on sets of files (which can be checked with `consentio`).

## How to use

Pass a target path (which falls back to `$CWD`) to the runner:

```bash
apto/main.sh --tz +02:00 path/to/files
```

With `-e` (or `--exif`) flag, by default exif metadata will be used as source of truth:

```bash
apto/main.sh --exif --tz +02:00 path/to/files
```

`Create Date` is preferred, falling back to `Date/Time Original` when it is absent —
messenger exports and some re-encodes strip the former but keep the latter.

Conversely, with `-f` (or `--fs`) flag, FS timestamps will be used:

```bash
apto/main.sh --fs --tz +02:00 path/to/files
```

With `-n` (or `--name`) flag, the script will try to infer the date from filename:

```bash
apto/main.sh --name --tz +02:00 path/to/files
```

In some cases, `-s` (or `--smart`) flag might be useful as well, for letting the tool smartly decide:

```bash
apto/main.sh --smart --tz +02:00 path/to/files
```

`--tz` is mandatory (e.g. `--tz +02:00`). The script will fail if not provided.

## Supported formats

`3gp`, `arw`, `avi`, `bmp`, `dng`, `gif`, `heic`, `jpeg`, `jpg`, `m4v`, `mkv`, `mov`, `mp4`, `nef`, `nrw`, `png`, `psd`, `tif`, `tiff`, `webp`, `wmv`.

Dates on `gif` and `psd` files live in XMP. A `bmp` file carries the date
in the filename only: exiftool cannot write BMP metadata, so `apto` warns
on stderr and renames the file without writing any tag or stamp.

## Forged dates

When the winning date does not come from the file's own EXIF (`--fs`,
`--name`, `--smart` falling back, interactive choice, `--time`), the written
dates are forged. `apto` stamps the run in `UserComment` as JSON:

```json
{
  "v": 1,
  "apto": {
    "cli": "apto --fs --tz +02:00",
    "source": "fs",
    "when": "2026-12-02T10:00:00+0100",
    "backup": {
      "CreateDate": "2021:04:25 12:01:00",
      "DateTimeOriginal": null,
      "MediaCreateDate": null,
      "DateTime": null
    }
  }
}
```

`backup` holds the original values of the rewritten date tags (`null` when a
tag was absent). A stamp for the same tool keeps the first run's backup. A
pre-existing non-JSON comment is preserved under `note`. With `--exif`, no
stamp is written: the date comes from the file itself. A `bmp` file cannot
carry a stamp: it holds no metadata block, so the date lives in the
filename only. The stamp needs `exiftool` and `jq`.
