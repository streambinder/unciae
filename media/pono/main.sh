#!/bin/bash

# auxiliary functions

function help() {
	echo -e "Usage:\n\t$(basename "$0") [-d/--dry-run] [--force] [--hook command] -a <address|@lat,lon> [<path>...]\n\n  Address can be a place name to geocode (e.g. \"Via Petroselli 50, Roma\") or direct coordinates\n  as @<lat>,<lon> (e.g. @41.9028,12.4964) to skip geocoding and use the given position directly.\n\n  By default GPS is written only to files lacking coordinates; files that already\n  carry them are skipped. --force overwrites existing coordinates as well."
}

# shell setup

set -euo pipefail

# merge a tool stamp entry into the JSON in UserComment: the entry lands under
# its tool key, an existing backup for that tool is kept (first run wins), and
# a pre-existing non-JSON comment is preserved under "note"
function merge_stamp() {
	local existing="$1" tool="$2" entry="$3"
	jq -cn --arg existing "${existing}" --arg tool "${tool}" --argjson entry "${entry}" '
		(if $existing == "" then {v: 1}
		 elif ($existing | try fromjson catch null | type) == "object" then ($existing | fromjson)
		 else {v: 1, note: $existing} end)
		| .v //= 1
		| (if (.[$tool] | type) == "object" and (.[$tool] | has("backup"))
			then .[$tool].backup else $entry.backup end) as $backup
		| .[$tool] = $entry
		| .[$tool].backup = $backup'
}

# arguments parsing

ADDRESS=""
HOOK=""
DRY_RUN=0
FORCE=0
TARGETS=()
EXTS=(
	3gp
	arw
	avi
	bmp
	dng
	gif
	heic
	jpeg
	jpg
	m4v
	mov
	mp4
	nef
	nrw
	png
	psd
	tif
	tiff
	webp
	wmv
)

while [[ $# -gt 0 ]]; do
	case "$1" in
	-h | --help)
		help
		exit 0
		;;
	-d | --dry-run)
		DRY_RUN=1
		;;
	--force)
		FORCE=1
		;;
	-a | --address)
		ADDRESS="$2"
		shift || echo -n
		;;
	--hook)
		HOOK="$2"
		shift || echo -n
		;;
	*)
		TARGETS+=("$1")
		;;
	esac
	shift || echo -n
done

# arguments validation

if [ -z "${TARGETS[0]}" ] || [ -z "${ADDRESS}" ]; then
	help
	exit 1
fi

# one timestamp for the whole run, used in the forged-metadata stamps
STAMP_WHEN="$(date +%Y-%m-%dT%H:%M:%S%z)"
if [ "${ADDRESS:0:1}" = "@" ]; then
	PONO_SOURCE="direct"
else
	PONO_SOURCE="geocode"
fi

# effective script

if [ "${ADDRESS:0:1}" = "@" ]; then
	coords="${ADDRESS/@/}"
	latitude="$(awk -F',' '{print $1}' <<<"${coords}" | xargs)"
	longitude="$(awk -F',' '{print $2}' <<<"${coords}" | xargs)"
	name=""
	if [ "${DRY_RUN}" = 1 ]; then
		name="$(curl -s "https://nominatim.openstreetmap.org/reverse?format=json&lat=${latitude}&lon=${longitude}" | jq -r '.display_name')"
	fi
else
	echo "Fetching coordinates for ${ADDRESS}..."
	address_encoded="$(jq -rn --arg address "${ADDRESS}" '$address|@uri')"
	osm_data="$(curl -s "https://nominatim.openstreetmap.org/search?format=json&q=${address_encoded}")"
	# Nominatim can return the same place once per OSM object that
	# carries its name. Collapse equal display names and keep the
	# first result of each, in result order.
	osm_data="$(jq -c 'reduce .[] as $r ([]; if any(.[]; .display_name == $r.display_name) then . else . + [$r] end)' <<<"${osm_data}")"
	osm_results="$(jq -r length <<<"${osm_data}")"
	if [ "${osm_results}" -eq 0 ]; then
		echo "No results found."
		exit 1
	elif [ "${osm_results}" -gt 1 ]; then
		echo "Query returned more than one result:"
		jq -r '.[]|("- " + .display_name)' <<<"${osm_data}"
		exit 1
	fi
	name="$(jq -r '.[0].display_name' <<<"${osm_data}")"
	latitude="$(jq -r '.[0].lat' <<<"${osm_data}")"
	longitude="$(jq -r '.[0].lon' <<<"${osm_data}")"
fi

if [ -n "${name}" ]; then
	echo "Found ${name}: lat ${latitude}, lon ${longitude}"
else
	echo "Using coordinates: lat ${latitude}, lon ${longitude}"
fi

[ "${DRY_RUN}" = 1 ] && exit 0

exts="${EXTS[*]}"
exts="${exts// /|}"

# write GPS to one file. Unless --force is given, files that already carry
# coordinates are left alone (-if guard); exiftool exits 2 for those.
# the coordinates are assigned, never measured: the GPS block records the
# method and the geocoded place, and UserComment carries a JSON stamp of the
# run with the previous coordinates as backup
function write_gps() {
	local file="$1"
	local old_gps="" old_lat="" old_lon=""
	local stamp_backup="" stamp_entry="" existing_comment="" merged_comment=""
	local gps_args=(-GPSProcessingMethod="MANUAL")
	local stamp_args=()
	[ -n "${name}" ] && gps_args+=(-GPSAreaInformation="${name}")
	if [ "${FORCE}" = 1 ]; then
		# --force overwrites real coordinates: read them first for the backup
		old_gps="$(exiftool -n -j -GPSLatitude -GPSLongitude "${file}" 2>/dev/null)" || return $?
		old_lat="$(jq -r '.[0].GPSLatitude // empty' <<<"${old_gps}")"
		old_lon="$(jq -r '.[0].GPSLongitude // empty' <<<"${old_gps}")"
	fi
	stamp_backup="$(jq -cn --arg lat "${old_lat}" --arg lon "${old_lon}" \
		'{GPSLatitude: (if $lat == "" then null else ($lat | tonumber) end),
		  GPSLongitude: (if $lon == "" then null else ($lon | tonumber) end)}')"
	stamp_entry="$(jq -cn --arg cli "pono -a \"${ADDRESS}\"" --arg source "${PONO_SOURCE}" --arg when "${STAMP_WHEN}" --argjson backup "${stamp_backup}" \
		'{cli: $cli, source: $source, when: $when, backup: $backup}')"
	existing_comment="$(exiftool -s3 -s -s -UserComment "${file}" 2>/dev/null || true)"
	merged_comment="$(merge_stamp "${existing_comment}" "pono" "${stamp_entry}")"
	stamp_args=(-UserComment="${merged_comment}")
	if [ "${FORCE}" = 1 ]; then
		exiftool -overwrite_original -m \
			-GPSPosition="${latitude},${longitude}" \
			-XMP:GPSLatitude="${latitude}" \
			-XMP:GPSLongitude="${longitude}" \
			"${gps_args[@]}" "${stamp_args[@]+"${stamp_args[@]}"}" \
			"${file}" || return $?
	else
		exiftool -overwrite_original -m -if "not \$GPSLatitude" \
			-GPSPosition="${latitude},${longitude}" \
			-XMP:GPSLatitude="${latitude}" \
			-XMP:GPSLongitude="${longitude}" \
			"${gps_args[@]}" "${stamp_args[@]+"${stamp_args[@]}"}" \
			"${file}" || return $?
	fi
}

FAILED=0
while read -r fname <&3; do
	basename="$(basename "${fname}")"
	echo "Processing ${basename}..."

	# exiftool cannot write BMP metadata at all: warn and skip the file
	# instead of failing the batch
	ext="$(echo "${fname##*.}" | tr '[:upper:]' '[:lower:]')"
	if [ "${ext}" = "bmp" ]; then
		echo "${basename} is BMP, exiftool cannot write its metadata: no GPS written" >&2
		continue
	fi

	# fetch original modification time
	timestamp="$(date -r "${fname}" "+%Y%m%d%H%M.%S")"

	# perform the changes; a nonzero status must not abort the batch
	status=0
	write_gps "${fname}" || status=$?
	case "${status}" in
	0)
		touch -c -a -m -t "${timestamp}" "${fname}"
		;;
	2)
		echo "Skipped (already geotagged): ${basename}"
		;;
	*)
		echo "Failed to write ${basename}" >&2
		FAILED=1
		;;
	esac

	# run hook
	[ -z "${HOOK}" ] || "${HOOK}" "${fname}"
done 3< <(
	find "${TARGETS[@]}" -type f -not -name '.*' | grep -iE ".*.(${exts})$"
)

exit "${FAILED}"
