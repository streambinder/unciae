# Pono

This script inflates media files with GPS coordinates for a given place.

## How to use

Pass an address to the runner:

```bash
pono/main.sh -a "Via Petroselli 50 00186 Roma" image.jpg
```

Or pass direct coordinates to skip geocoding:

```bash
pono/main.sh -a @41.9028,12.4964 image.jpg
```

The `-a` flag accepts either a place name (geocoded via OSM) or `@<lat>,<lon>` for direct positioning.

By default only files lacking coordinates are written; files that already
carry them are skipped. Pass `--force` to overwrite existing coordinates.

## Supported formats

`3gp`, `arw`, `avi`, `bmp`, `dng`, `gif`, `heic`, `jpeg`, `jpg`, `m4v`, `mov`, `mp4`, `nef`, `nrw`, `png`, `psd`, `tif`, `tiff`, `webp`, `wmv`.

Coordinates on `gif` and `psd` files live in XMP. A `bmp` file cannot carry
GPS metadata: exiftool cannot write BMP files, so `pono` warns on stderr and
skips the file without writing anything.

## Forged coordinates

`pono` writes assigned coordinates, never measured ones. Every write records
`GPSProcessingMethod` as `MANUAL` and, for a geocoded place, the place name in
`GPSAreaInformation`. It also stamps the run in `UserComment` as JSON:

```json
{
  "v": 1,
  "pono": {
    "cli": "pono -a \"1 Example Street, Testville\"",
    "source": "geocode",
    "when": "2026-12-02T10:00:00+0100",
    "backup": { "GPSLatitude": null, "GPSLongitude": null }
  }
}
```

`backup` holds the previous coordinates (`null` when the file had none). A
stamp for the same tool keeps the first run's backup. A pre-existing non-JSON
comment is preserved under `note`. The stamp needs `exiftool` and `jq`.
