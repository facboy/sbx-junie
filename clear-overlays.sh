#!/bin/bash

set -euo pipefail

CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}/agent-sbx"
PROJ_RAW="$(basename "${PWD}")"
PROJ="${PROJ_RAW//[^[:alnum:]._-]/_}"
PROJ_KEY="$(python3 -c 'import hashlib, sys; print(hashlib.md5(sys.argv[1].encode()).hexdigest())' "${PWD}")"
OV_ROOT="${CONFIG_HOME}/sbx-state/${PROJ}-${PROJ_KEY}/overlays"

if [[ ! -d "${OV_ROOT}" ]]; then
	echo "clear-overlays: no overlays directory for ${PWD} (${OV_ROOT})" >&2
	exit 1
fi

if [[ $# -eq 0 ]]; then
	echo "Usage: $(basename "$0") <overlay...> | --all" >&2
	echo "Available overlays in ${OV_ROOT}:" >&2
	ls -1 "${OV_ROOT}" >&2
	exit 1
fi

if [[ "$1" == "--all" ]]; then
	TARGETS=()
	for d in "${OV_ROOT}"/*; do
		[[ -d "${d}" ]] && TARGETS+=("$(basename "${d}")")
	done
else
	TARGETS=("$@")
fi

is_mounted() {
	local m="${1%/}"
	awk -v m="${m}" '$5 == m { found=1 } END { exit !found }' /proc/self/mountinfo
}

for name in "${TARGETS[@]}"; do
	if [[ -z "${name}" || "${name}" == */* || "${name}" == "." || "${name}" == ".." ]]; then
		echo "clear-overlays: invalid overlay name: ${name}" >&2
		exit 1
	fi

	dir="${OV_ROOT}/${name}"
	merged="${dir}/merged"
	if [[ ! -e "${dir}" ]]; then
		echo "clear-overlays: skipping ${name} (not present)"
		continue
	fi

	if is_mounted "${merged}"; then
		if command -v fusermount3 >/dev/null 2>&1 && fusermount3 -u "${merged}" 2>/dev/null; then
			:
		elif command -v fusermount >/dev/null 2>&1 && fusermount -u "${merged}" 2>/dev/null; then
			:
		else
			sudo umount "${merged}"
		fi
	fi

	if is_mounted "${merged}"; then
		echo "clear-overlays: ${merged} is still mounted (stop/rm any running sbx sandbox first)" >&2
		exit 1
	fi

	rm -rf "${dir}"
	echo "Cleared overlay: ${name}"
done
