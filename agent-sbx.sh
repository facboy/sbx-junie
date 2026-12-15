#!/bin/bash

set -eu

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"

AGENT="${AGENT_SBX_AGENT:-junie}"
SBX_KIT="${AGENT_SBX_BASE_KIT:-ghcr.io/facboy/agent-sbx:latest}"
SBX_NAME="${AGENT_SBX_NAME:-}"
EXTRA_ARGS=()
while [[ $# -gt 0 ]]; do
	case "$1" in
		--agent)
			[[ $# -ge 2 ]] || { echo "agent-sbx: --agent requires a value" >&2; exit 1; }
			AGENT="$2"
			shift 2
			;;
		--agent=*)
			AGENT="${1#--agent=}"
			shift
			;;
		--base-kit)
			[[ $# -ge 2 ]] || { echo "agent-sbx: --base-kit requires a value" >&2; exit 1; }
			SBX_KIT="$2"
			shift 2
			;;
		--base-kit=*)
			SBX_KIT="${1#--base-kit=}"
			shift
			;;
		--name)
			[[ $# -ge 2 ]] || { echo "agent-sbx: --name requires a value" >&2; exit 1; }
			SBX_NAME="$2"
			shift 2
			;;
		--name=*)
			SBX_NAME="${1#--name=}"
			shift
			;;
		--)
			shift
			EXTRA_ARGS=("$@")
			break
			;;
		*)
			echo "agent-sbx: unknown argument: $1" >&2
			exit 1
			;;
	esac
done

case "${AGENT}" in
	agy) AGENT="antigravity" ;;
	junie | antigravity) ;;
	*)
		echo "agent-sbx: --agent wants junie or antigravity (or agy), not '${AGENT}'" >&2
		exit 1
		;;
esac

SBX_COMMON_MIXIN="${SCRIPT_DIR}/common-mixin"
SBX_MIXIN="${SCRIPT_DIR}/${AGENT}-mixin"

CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}/agent-sbx"
SBX_STATE_DIR="${CONFIG_HOME}/sbx-state"
DOT_JUNIE_RO="${CONFIG_HOME}/junie_ro/_junie"
DOT_GEMINI_RO="${CONFIG_HOME}/gemini_ro/_gemini"
JUNIE_SHARE="${HOME}/.local/share/junie"

# Host tool chains. sbx mounts every argument at the host's own path and a
# sandbox cannot mount, so a tree the sandbox has to write to is given an overlay
# built here: the host tree is the read-only lower layer and the sandbox's writes
# land in a per-project upper layer. A venv records its interpreter by absolute
# path and pnpm keys its store to a version and a location, so these are reached
# by environment variable rather than by being moved.
USER_UV="${HOME}/.local/share/uv"
USER_UV_CACHE="${HOME}/.cache/uv"
USER_FNM="${HOME}/.local/share/fnm"
USER_PNPM="${HOME}/.local/share/pnpm"
USER_PNPM_CACHE="${HOME}/.cache/pnpm"
USER_PW_CACHE="${HOME}/.cache/ms-playwright"

PROJ_RAW="$(basename "$(pwd)")"
PROJ="${PROJ_RAW//[^[:alnum:]._-]/_}"
if [[ -z "${SBX_NAME}" ]]; then
	SBX_NAME="${AGENT}-${PROJ_RAW//[^[:alnum:].-]/-}"
fi
# The state directory is keyed on the project's whole path, not just its name:
# two checkouts whose directories happen to share a name are two projects, and
# their sessions and caches must not mix. The relay secret is keyed on the same
# path, so the two name the same project.
PROJ_KEY="$(python3 -c 'import hashlib, sys; print(hashlib.md5(sys.argv[1].encode()).hexdigest())' \
	"${PWD}")"

# One directory per project holds everything that project's sandbox leaves behind:
# the Junie home it writes to, and the overlays that layer its uv and pnpm writes
# over the host's read-only trees. Overlays are a sibling of the Junie home, not
# inside it -- the Junie home is mounted into the sandbox, and a mount nested
# under it would both be unreliable and expose the writable layer to the agent.
PROJ_DIR="${SBX_STATE_DIR}/${PROJ}-${PROJ_KEY}"
JUNIE_HOME="${PROJ_DIR}/_junie"
GEMINI_HOME="${PROJ_DIR}/_gemini"
OV_ROOT="${PROJ_DIR}/overlays"

# A state directory named for the project alone sits beside the current one when
# a run predating the digest key has written it. Its `_junie` holds the sessions
# the CLI recorded, so it is renamed the first time rather than abandoned. A
# directory with an overlay still mounted under it is left where it is: that mount
# is a path inside it, and moving it would leave the mount naming nothing.
LEGACY_DIR="${SBX_STATE_DIR}/${PROJ_RAW}"
if [[ -d "${LEGACY_DIR}" && ! -e "${PROJ_DIR}" ]]; then
	if grep -qF " ${LEGACY_DIR}/" /proc/self/mounts 2> /dev/null; then
		echo "agent-sbx: leaving ${LEGACY_DIR} in place: an overlay under it is" >&2
		echo "  still mounted, so its sessions start fresh in ${PROJ_DIR}" >&2
	elif ! mv "${LEGACY_DIR}" "${PROJ_DIR}" 2> /dev/null; then
		echo "agent-sbx: could not move ${LEGACY_DIR} to ${PROJ_DIR}," >&2
		echo "  so this run starts from a fresh state directory" >&2
	fi
fi

# Per-project settings: which of the host's tool trees this project's sandbox
# gets, and the host paths it mounts beyond them. They come from
# `.sbx/config.toml` (or legacy `.junie/sbx.toml`) in the project directory, as
# `uv` and `pnpm` booleans and a `mounts` list of host paths; the booleans
# default to on and the list to empty. `AGENT_SBX_UV` and `AGENT_SBX_PNPM`
# override the booleans for a single run. Node and the Playwright browsers follow
# pnpm: the tree pnpm runs on and the browsers it drives go with it.
CONFIG_FILE="${PWD}/.sbx/config.toml"
if [[ ! -f "${CONFIG_FILE}" && -f "${PWD}/.junie/sbx.toml" ]]; then
	CONFIG_FILE="${PWD}/.junie/sbx.toml"
	echo "agent-sbx: .junie/sbx.toml is deprecated; move it to .sbx/config.toml" >&2
fi
UV_ON=1
PNPM_ON=1
CUSTOM_MOUNTS=()

switch_value() {
	case "$1" in
		1 | true | yes | on) echo 1 ;;
		0 | false | no | off) echo 0 ;;
		*)
			echo "agent-sbx: $2 wants true or false, not '$1'" >&2
			exit 1
			;;
	esac
}

# tomllib is the stdlib reader the relay daemon also uses, so a file that will
# not parse stops the run rather than leaving a setting looking set when it never
# loaded. A mount is a host path, read-only with `:ro`, and `~/` is expanded
# here since TOML has no shell to do it.
read_config_file() {
	python3 - "${CONFIG_FILE}" "${PWD}" "${CONFIG_HOME}" <<-'PY'
		import hashlib, json, os, sys, tomllib

		try:
		    with open(sys.argv[1], "rb") as handle:
		        document = tomllib.load(handle)
		except (OSError, tomllib.TOMLDecodeError) as err:
		    sys.stderr.write("agent-sbx: %s: %s\n" % (sys.argv[1], err))
		    raise SystemExit(1)
		for name in ("uv", "pnpm"):
		    if name not in document:
		        continue
		    value = document[name]
		    if not isinstance(value, bool):
		        sys.stderr.write("agent-sbx: %s wants true or false, not %r\n"
		                         % (name, value))
		        raise SystemExit(1)
		    print("%s=%d" % (name, value))

		mounts = document.get("mounts", [])
		if not isinstance(mounts, list) or not all(isinstance(entry, str)
		                                           for entry in mounts):
		    sys.stderr.write("agent-sbx: %s: mounts wants a list of host paths\n"
		                     % sys.argv[1])
		    raise SystemExit(1)

		# A `mounts` entry names a host path for the sandbox, and the file naming
		# it sits in the project the agent can write. So an entry outside the
		# project is a request the operator grants, not one this script can take
		# on trust: it is allowed once the approval is recorded beside the relay
		# secrets, where nothing in the sandbox can reach. An agent-added entry
		# stops the run and names the command that grants it.
		root_project = os.path.realpath(sys.argv[2])
		approvals_dir = os.path.join(sys.argv[3], "mount-approvals")
		approvals_path = os.path.join(
		    approvals_dir, hashlib.md5(sys.argv[2].encode()).hexdigest() + ".json")
		# The relay secrets authorise each sandbox to its own project's IDE, and
		# the approvals here are what let a mount through, so neither is ever
		# mountable -- nor is any directory that holds one. No approval lifts
		# that, which is what stops `/` from reading as harmless.
		config_home_real = os.path.realpath(sys.argv[3])
		secrets = os.path.realpath(os.path.join(sys.argv[3], "relay-secrets"))
		private = (("the relay secrets", secrets),
		           ("the mount approvals", approvals_dir),
		           ("the sandbox configuration directory", config_home_real))
		protected_workspace = (
		    os.path.join(root_project, ".git"),
		    os.path.join(root_project, ".idea"),
		    os.path.realpath(os.path.join(root_project, ".git")),
		    os.path.realpath(os.path.join(root_project, ".idea")),
		)

		def under(parent, child):
		    """`child` is `parent`, or sits beneath it."""
		    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)

		def real(path):
		    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))

		approved = []
		try:
		    with open(approvals_path) as handle:
		        approved = json.load(handle).get("mounts", [])
		except (OSError, ValueError):
		    approved = []

		def is_approved(path, mode_suffix):
		    """Return whether `path` is approved for `mode_suffix` (``""`` or ``":ro"``)."""
		    if path in approved:
		        return True
		    return mode_suffix == ":ro" and (path + ":ro") in approved

		def record(path, mode_suffix):
		    """Add `path` (with optional `:ro` suffix) to this project's recorded approvals."""
		    os.makedirs(approvals_dir, mode=0o700, exist_ok=True)
		    os.chmod(approvals_dir, 0o700)
		    updated = [item for item in approved if mode_suffix or item != path + ":ro"]
		    updated.append(path + mode_suffix)
		    fd = os.open(approvals_path,
		                 os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
		    with os.fdopen(fd, "w") as handle:
		        json.dump({"project_path": sys.argv[2],
		                   "mounts": sorted(set(updated))}, handle)
		    os.chmod(approvals_path, 0o600)
		    mode_label = "read-only" if mode_suffix == ":ro" else "read-write"
		    sys.stderr.write("agent-sbx: approved %s (%s) for this project\n" % (path, mode_label))

		granted = [real(entry) for entry in
		           os.environ.get("AGENT_SBX_APPROVE_MOUNTS", "").split(os.pathsep)
		           if entry.strip()]

		for entry in mounts:
		    # An entry naming no path is refused rather than reduced to the
		    # working directory, which is what `abspath` would make of it.
		    if "\n" in entry or not entry.strip():
		        sys.stderr.write("agent-sbx: %s: mounts names %r, which is no host path\n"
		                         % (sys.argv[1], entry))
		        raise SystemExit(1)
		    # A bare `:ro` names the marker and no path, which is a different
		    # mistake from naming one the host does not have.
		    if entry.endswith(":ro") and not entry[:-3].strip():
		        sys.stderr.write("agent-sbx: %s: mounts names %r, which is only the "
		                         "read-only marker: give the host path before it\n"
		                         % (sys.argv[1], entry))
		        raise SystemExit(1)
		    path = os.path.abspath(os.path.expanduser(entry))
		    ro = ""
		    if entry.endswith(":ro"):
		        # A trailing `:ro` is the marker, so the path it is read off is the
		        # one that gets mounted -- `sbx` strips that suffix itself, and
		        # there is no spelling for a directory whose own name ends in it.
		        # When only that full name exists, the entry cannot mean what it
		        # says, and saying so beats mounting a path the user did not name.
		        stripped_path = os.path.abspath(os.path.expanduser(entry[:-3]))
		        if os.path.exists(path) and not os.path.exists(stripped_path):
		            sys.stderr.write(
		                "agent-sbx: %s: mounts names %r, which is the read-only marker "
		                "on %r -- a trailing :ro always means read-only, so a directory "
		                "whose name ends in one cannot be mounted; rename it\n"
		                % (sys.argv[1], entry, stripped_path))
		            raise SystemExit(1)
		        path, ro = stripped_path, ":ro"
		    if "\n" in entry or not os.path.exists(path):
		        sys.stderr.write("agent-sbx: %s: mounts names %r, which is no host path\n"
		                         % (sys.argv[1], entry))
		        raise SystemExit(1)
		    # `realpath` after the existence check, so a symlink is judged by
		    # where it lands rather than by the name it was given.
		    landed = real(path)
		    for label, kept in private:
		        if under(kept, landed) or under(landed, kept):
		            sys.stderr.write(
		                "agent-sbx: %s: mounts names %r, which touches %s. That is "
		                "never mounted, with or without an approval\n"
		                % (sys.argv[1], entry, label))
		            raise SystemExit(1)
		    if landed == root_project or any(under(p, landed) for p in protected_workspace):
		        sys.stderr.write(
		            "agent-sbx: %s: mounts names %r, which touches a protected workspace path\n"
		            % (sys.argv[1], entry))
		        raise SystemExit(1)
		    if not under(root_project, landed):
		        if landed in granted and not is_approved(landed, ro):
		            record(landed, ro)
		            if not ro:
		                approved = [item for item in approved if item != landed + ":ro"]
		            approved.append(landed + ro)
		        if not is_approved(landed, ro):
		            mode_label = "read-only" if ro == ":ro" else "read-write"
		            sys.stderr.write(
		                "agent-sbx: %s: mounts names %r, which is outside the project "
		                "and not approved (%s) for it.\n"
		                "  Approve it once for this project with:\n"
		                "    AGENT_SBX_APPROVE_MOUNTS=%s agent-sbx.sh\n"
		                % (sys.argv[1], entry, mode_label, landed))
		            raise SystemExit(1)
		    print("mount=%s%s" % (landed, ro))
	PY
}

if [[ -f "${CONFIG_FILE}" ]]; then
	settings="$(read_config_file)"
	while IFS='=' read -r name value; do
		case "${name}" in
			uv) UV_ON="$(switch_value "${value}" "${CONFIG_FILE}")" ;;
			pnpm) PNPM_ON="$(switch_value "${value}" "${CONFIG_FILE}")" ;;
			mount) CUSTOM_MOUNTS+=("${value}") ;;
		esac
	done <<< "${settings}"
fi

if [[ -n "${AGENT_SBX_UV:-}" ]]; then
	UV_ON="$(switch_value "${AGENT_SBX_UV}" "AGENT_SBX_UV")"
fi
if [[ -n "${AGENT_SBX_PNPM:-}" ]]; then
	PNPM_ON="$(switch_value "${AGENT_SBX_PNPM}" "AGENT_SBX_PNPM")"
fi

# One secret per project, provisioned here and handed to the sandbox: the host
# relay daemon splices a connection only when its preamble carries the secret
# recorded for the project the digest resolves to. Loopback is shared with every
# other process on the host -- other users, other sandboxes -- so without it any
# caller could name another project's digest and reach that project's IDE.
SECRETS_DIR="${CONFIG_HOME}/relay-secrets"
provision_relay_secret() {
	umask 077
	mkdir -p "${SECRETS_DIR}"
	# The daemon refuses to start on a secret another local user can reach, so
	# both levels are tightened on every run: a directory left at a wider mode by
	# any run or umask would otherwise stop the relay.
	chmod 700 "${SECRETS_DIR}"
	python3 - "${SECRETS_DIR}" "${PWD}" <<-'PY'
		import hashlib, json, os, sys

		secrets_dir, project = sys.argv[1], sys.argv[2]
		path = os.path.join(secrets_dir, hashlib.md5(project.encode()).hexdigest() + ".json")

		# Kept across runs: a new secret would leave a running sandbox relaying
		# nothing until it was restarted.
		if os.path.exists(path):
		    os.chmod(path, 0o600)
		    with open(path) as handle:
		        print(json.load(handle)["secret"])
		    raise SystemExit

		secret = os.urandom(32).hex()
		with open(path, "w") as handle:
		    json.dump({"project_path": project, "secret": secret}, handle)
		os.chmod(path, 0o600)
		print(secret)
	PY
}
RELAY_SECRET="$(provision_relay_secret)"

ensure_real_dir() {
	local dir="$1"
	if [[ -L "${dir}" || ( -e "${dir}" && ! -d "${dir}" ) ]]; then
		rm -f "${dir}"
	fi
	mkdir -p "${dir}"
}

init_junie_home() {
	ensure_real_dir "${JUNIE_HOME}"
	ensure_real_dir "${JUNIE_HOME}/sessions"

	# `-sfn` per name, so a rerun replaces the links rather than failing on the
	# ones already there.
	local name
	for name in AGENTS.md docs tools; do
		/usr/bin/ln -sfn "${DOT_JUNIE_RO}/${name}" "${JUNIE_HOME}/${name}"
	done

	# Seeded only into a home that has no index yet, and filtered to this
	# project: the host's index.jsonl records every project on the host, so
	# copying it whole would leak other projects' paths and session metadata.
	if [[ -L "${JUNIE_HOME}/sessions/index.jsonl" ]]; then
		rm -f "${JUNIE_HOME}/sessions/index.jsonl"
	fi
	if [[ ! -e "${JUNIE_HOME}/sessions/index.jsonl" &&
		-f "${DOT_JUNIE_RO}/sessions/index.jsonl" ]]; then
		python3 - "${DOT_JUNIE_RO}/sessions/index.jsonl" "${JUNIE_HOME}/sessions/index.jsonl" "${PWD}" <<-'PY'
			import json, os, sys

			src, dst, project = sys.argv[1], sys.argv[2], sys.argv[3]
			wanted = os.path.realpath(project)
			kept = []
			try:
			    with open(src) as handle:
			        for line in handle:
			            raw = line.strip()
			            if not raw:
			                continue
			            try:
			                entry = json.loads(raw)
			            except ValueError:
			                continue
			            recorded = entry.get("projectDir")
			            if isinstance(recorded, str) and os.path.realpath(recorded) == wanted:
			                kept.append(raw + "\n")
			except OSError:
			    pass
			fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
			with os.fdopen(fd, "w") as handle:
			    handle.writelines(kept)
		PY
	fi

	# The host's session directories, linked on every run so one recorded after
	# setup is reachable too, and only this project's: `~/.junie` holds every
	# project's transcripts, and a sandbox holding one project must not read
	# another's. `index.jsonl` maps a session to the project that recorded it, so
	# a session it does not map is not linked.
	local session
	for session in "${DOT_JUNIE_RO}"/sessions/session-*; do
		[[ -e "${session}" ]] || continue
		this_project_session "${session##*/}" || continue
		if [[ -e "${JUNIE_HOME}/sessions/${session##*/}" &&
			! -L "${JUNIE_HOME}/sessions/${session##*/}" ]]; then
			continue
		fi
		/usr/bin/ln -sfn "${session}" "${JUNIE_HOME}/sessions/${session##*/}"
	done
}

init_gemini_home() {
	ensure_real_dir "${GEMINI_HOME}"
	ensure_real_dir "${GEMINI_HOME}/antigravity-cli"
	ensure_real_dir "${GEMINI_HOME}/config"

	local name
	for name in AGENTS.md docs tools; do
		if [[ -e "${DOT_JUNIE_RO}/${name}" ]]; then
			/usr/bin/ln -sfn "${DOT_JUNIE_RO}/${name}" "${GEMINI_HOME}/${name}"
		fi
	done

	if [[ -d "${DOT_GEMINI_RO}" ]]; then
		local top_name cli_name
		for top_name in AGENTS.md GEMINI.md; do
			if [[ -e "${DOT_GEMINI_RO}/${top_name}" ]]; then
				/usr/bin/ln -sfn "${DOT_GEMINI_RO}/${top_name}" "${GEMINI_HOME}/${top_name}"
			fi
		done
		rm -f "${GEMINI_HOME}/antigravity-cli/antigravity-oauth-token"
		if [[ -L "${GEMINI_HOME}/antigravity-cli/antigravity-oauth-token-unified" ]]; then
			rm -f "${GEMINI_HOME}/antigravity-cli/antigravity-oauth-token-unified"
		fi
		for cli_name in installation_id skills rules plugins hooks AGENTS.md GEMINI.md; do
			if [[ -e "${DOT_GEMINI_RO}/antigravity-cli/${cli_name}" ]]; then
				/usr/bin/ln -sfn "${DOT_GEMINI_RO}/antigravity-cli/${cli_name}" "${GEMINI_HOME}/antigravity-cli/${cli_name}"
			fi
		done
		if [[ -f "${DOT_GEMINI_RO}/antigravity-cli/settings.json" ]]; then
			python3 - "${DOT_GEMINI_RO}/antigravity-cli/settings.json" "${GEMINI_HOME}/antigravity-cli/settings.json" <<-'PY'
				import os, shutil, sys

				src, dst = sys.argv[1], sys.argv[2]
				if os.path.islink(dst):
				    os.unlink(dst)
				try:
				    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
				except FileExistsError:
				    raise SystemExit(0)
				with open(src, "rb") as in_handle, os.fdopen(fd, "wb") as out_handle:
				    shutil.copyfileobj(in_handle, out_handle)
			PY
		fi
	fi
}

# Whether the host's `index.jsonl` maps `session` to this project. Read from the
# read-only view, which is the host's own file, and compared on the resolved
# project path so a session recorded through a symlink still matches.
this_project_session() {
	python3 - "${DOT_JUNIE_RO}/sessions/index.jsonl" "$1" "${PWD}" <<-'PY'
		import json, os, sys

		index, session, project = sys.argv[1], sys.argv[2], sys.argv[3]
		wanted = os.path.realpath(project)
		try:
		    with open(index) as handle:
		        for line in handle:
		            line = line.strip()
		            if not line:
		                continue
		            try:
		                entry = json.loads(line)
		            except ValueError:
		                continue
		            if entry.get("sessionId") != session:
		                continue
		            recorded = entry.get("projectDir")
		            if isinstance(recorded, str) and os.path.realpath(recorded) == wanted:
		                raise SystemExit(0)
		except OSError:
		    pass
		raise SystemExit(1)
	PY
}

# Overlays lower onto a per-project upper layer, leaving the merged path in
# MERGED_PATH. Mounting needs CAP_SYS_ADMIN, which the host provides through
# either fuse-overlayfs (FUSE, no root) or passwordless sudo.
#
# A path the overlay did not really cover is mounted read-only instead, never
# read-write. `fuse-overlayfs` can exit 0 without mounting, and a mount that
# silently did nothing leaves the merged path as the host's own cache directory:
# a sandbox write then lands in the host's `~/.cache`, which is the one thing the
# overlay exists to prevent. OVERLAY_RO records which of the two happened, so the
# mount entry carries `:ro` when the overlay is absent.
merge_overlay() {
	local lower="$1" base="${OV_ROOT}/$2" opts
	MERGED_PATH="${base}/merged"
	OVERLAY_RO=""
	mkdir -p "${base}/upper" "${base}/work" "${MERGED_PATH}"

	[[ -d "${lower}" ]] || return 0
	if overlay_in_force "${base}" "${MERGED_PATH}"; then
		return 0
	fi

	opts="lowerdir=${lower},upperdir=${base}/upper,workdir=${base}/work"
	if command -v fuse-overlayfs > /dev/null 2>&1; then
		fuse-overlayfs -o "${opts}" "${MERGED_PATH}" ||
			echo "agent-sbx: fuse-overlayfs failed for ${lower}" >&2
	elif sudo -n true 2> /dev/null; then
		sudo -n mount -t overlay overlay -o "${opts}" "${MERGED_PATH}" ||
			echo "agent-sbx: mount failed for ${lower}" >&2
	else
		echo "agent-sbx: cannot overlay ${lower}: install fuse-overlayfs or allow passwordless sudo" >&2
	fi

	# Only a mount this call made counts, and only if it is really an overlay:
	# `fuse-overlayfs` can report success and mount nothing, and a merged path
	# with no overlay under it is the lower tree itself.
	if ! overlay_in_force "${base}" "${MERGED_PATH}"; then
		OVERLAY_RO=":ro"
		echo "agent-sbx: ${lower} has no overlay, so it is mounted read-only:" >&2
		echo "  writes there fail instead of being layered over the tree below." >&2
		echo "  Install fuse-overlayfs (or allow passwordless sudo) to make it writable." >&2
	fi
}

# Whether `merged` is a distinct overlay mount for this project's layers. A merged
# directory that is not its own mount, or whose mount is not an overlay, is the
# lower tree itself and is not the merge this run asked for.
#
# The filesystem type decides it, not the mount options: `mount -t overlay`
# reports `overlay`, and `fuse-overlayfs` reports `fuse.fuse-overlayfs` -- its
# options live in the fuse process, so `upperdir=` never appears in the line. A
# trailing separator is stripped first, since `mountinfo` names a mount point
# without one.
overlay_in_force() {
	local base="$1" merged="${2%/}" entry fstype
	[[ -d "${base}/upper" && -d "${base}/work" ]] || return 1
	entry="$(awk -v m="${merged}" '$5 == m {print}' /proc/self/mountinfo)"
	[[ -n "${entry}" ]] || return 1
	# The type is the field after the `-` separator, which is the only stable
	# position: a mount with no source shifts the fields after it.
	fstype="$(printf '%s\n' "${entry}" | awk '{for (i = 1; i <= NF; i++) if ($i == "-") { print $(i + 1); exit }}')"
	case "${fstype}" in
		overlay)
			# The options are visible for this one, so this project's own upper
			# is worth confirming when they name one.
			[[ "${entry}" == *"upperdir="* && "${entry}" != *"upperdir=${base}/upper"* ]] && return 1
			return 0
			;;
		fuse.*overlay*) return 0 ;;
		*) return 1 ;;
	esac
}

# Each agent home links instructions and shared host config out of the
# read-only views `setup-agent-sbx.sh` mounts. An empty view mounts without
# complaint and leaves the sandbox with none of them, so an unfinished setup
# is reported here rather than mounted.
if [[ "${AGENT}" == "junie" ]]; then
	if [[ -z "$(ls -A "${DOT_JUNIE_RO}" 2> /dev/null)" ]]; then
		echo "agent-sbx: ${DOT_JUNIE_RO} is empty or missing; run setup-agent-sbx.sh" >&2
		exit 1
	fi
	init_junie_home
else
	if [[ -z "$(ls -A "${DOT_JUNIE_RO}" 2> /dev/null)" &&
		-z "$(ls -A "${DOT_GEMINI_RO}" 2> /dev/null)" ]]; then
		echo "agent-sbx: ${DOT_JUNIE_RO} and ${DOT_GEMINI_RO} are empty or missing; run setup-agent-sbx.sh" >&2
		exit 1
	fi
	init_gemini_home
fi

# Only a tree its switch left on is overlaid and mounted; an off tree is absent
# from the sandbox entirely, so its cache and store stay the host's alone.
#
# Each merged tree is mounted read-write only when its overlay is really in force.
# Without one the merged path is the host tree itself, so the entry carries `:ro`
# and the sandbox's write fails instead of landing in the host's cache.
UV_CACHE_MERGED=""
UV_TOOLS_MERGED=""
PNPM_CACHE_MERGED=""
PNPM_MERGED=""
PW_CACHE_MERGED=""
UV_CACHE_RO=""
UV_TOOLS_RO=""
PNPM_CACHE_RO=""
PNPM_RO=""
PW_CACHE_RO=""

if [[ "${UV_ON}" == 1 ]]; then
	merge_overlay "${USER_UV_CACHE}" uv-cache
	UV_CACHE_MERGED="${MERGED_PATH}"
	UV_CACHE_RO="${OVERLAY_RO}"
	merge_overlay "${USER_UV}/tools" uv-tools
	UV_TOOLS_MERGED="${MERGED_PATH}"
	UV_TOOLS_RO="${OVERLAY_RO}"
fi
if [[ "${PNPM_ON}" == 1 ]]; then
	merge_overlay "${USER_PNPM_CACHE}" pnpm-cache
	PNPM_CACHE_MERGED="${MERGED_PATH}"
	PNPM_CACHE_RO="${OVERLAY_RO}"
	merge_overlay "${USER_PNPM}" pnpm
	PNPM_MERGED="${MERGED_PATH}"
	PNPM_RO="${OVERLAY_RO}"
	merge_overlay "${USER_PW_CACHE}" ms-playwright
	PW_CACHE_MERGED="${MERGED_PATH}"
	PW_CACHE_RO="${OVERLAY_RO}"
fi

# sbx rejects a mount whose host path is missing, so the optional host trees are
# added only when present. The overlays this script creates always exist.
add_mount() {
	if [[ -e "$1" ]]; then
		MOUNTS+=("$1$2")
	fi
}

add_junie_ro_mounts() {
	local name
	for name in AGENTS.md docs tools; do
		add_mount "${DOT_JUNIE_RO}/${name}" ":ro"
	done
}

add_gemini_ro_mounts() {
	local top_name cli_name
	for top_name in AGENTS.md GEMINI.md; do
		add_mount "${DOT_GEMINI_RO}/${top_name}" ":ro"
	done
	for cli_name in installation_id skills rules plugins hooks AGENTS.md GEMINI.md; do
		add_mount "${DOT_GEMINI_RO}/antigravity-cli/${cli_name}" ":ro"
	done
}

add_workspace_protection_mounts() {
	if [[ -d "${PWD}/.idea" && ! -L "${PWD}/.idea" ]]; then
		MOUNTS+=("${PWD}/.idea:ro")
	fi
	if [[ -d "${PWD}/.git" && ! -L "${PWD}/.git" ]]; then
		MOUNTS+=("${PWD}/.git")
		if [[ ! -e "${PWD}/.git/hooks" && ! -L "${PWD}/.git/hooks" ]]; then
			mkdir -p "${PWD}/.git/hooks"
		fi
		if [[ -d "${PWD}/.git/hooks" && ! -L "${PWD}/.git/hooks" ]]; then
			MOUNTS+=("${PWD}/.git/hooks:ro")
		fi
		if [[ -f "${PWD}/.git/config" && ! -L "${PWD}/.git/config" ]]; then
			MOUNTS+=("${PWD}/.git/config:ro")
		fi
		if [[ -d "${PWD}/.git/modules" && ! -L "${PWD}/.git/modules" ]]; then
			local mod_cfg mod_dir
			while IFS= read -r -d '' mod_cfg; do
				mod_dir="${mod_cfg%/config}"
				[[ -L "${mod_dir}" || -L "${mod_cfg}" ]] && continue
				MOUNTS+=("${mod_dir}")
				if [[ ! -e "${mod_dir}/hooks" && ! -L "${mod_dir}/hooks" ]]; then
					mkdir -p "${mod_dir}/hooks"
				fi
				if [[ -d "${mod_dir}/hooks" && ! -L "${mod_dir}/hooks" ]]; then
					MOUNTS+=("${mod_dir}/hooks:ro")
				fi
				MOUNTS+=("${mod_cfg}:ro")
			done < <(find "${PWD}/.git/modules" -name config -type f -print0 2>/dev/null)
		fi
	elif [[ -f "${PWD}/.git" && ! -L "${PWD}/.git" ]]; then
		MOUNTS+=("${PWD}/.git:ro")
		local wt_mount
		while IFS= read -r wt_mount; do
			[[ -n "${wt_mount}" ]] && MOUNTS+=("${wt_mount}")
		done < <(python3 - "${PWD}" "${CONFIG_HOME}" <<-'PY'
			import os, sys

			proj, config_home = sys.argv[1], sys.argv[2]
			dot_git = os.path.join(proj, ".git")
			try:
			    with open(dot_git, encoding="utf-8", errors="replace") as handle:
			        lines = handle.read().splitlines()
			except OSError:
			    raise SystemExit(0)
			gitdir_raw = None
			for line in lines:
			    if line.startswith("gitdir:"):
			        gitdir_raw = line[len("gitdir:"):].strip()
			        break
			if not gitdir_raw:
			    raise SystemExit(0)
			gitdir = os.path.realpath(
			    gitdir_raw if os.path.isabs(gitdir_raw) else os.path.join(proj, gitdir_raw)
			)
			if not os.path.isdir(gitdir) or not os.path.isfile(os.path.join(gitdir, "HEAD")):
			    raise SystemExit(0)

			def touches_private(path):
			    kept = os.path.realpath(config_home)
			    return path == kept or path.startswith(kept + os.sep) or kept.startswith(path + os.sep)

			proj_real = os.path.realpath(proj)
			dot_git_real = os.path.realpath(dot_git)
			gitdir_backref = os.path.join(gitdir, "gitdir")
			if not (gitdir == proj_real or gitdir.startswith(proj_real + os.sep)):
			    if not os.path.isfile(gitdir_backref) or os.path.islink(gitdir_backref):
			        raise SystemExit(0)
			    try:
			        with open(gitdir_backref, encoding="utf-8", errors="replace") as handle:
			            backref_raw = handle.read().strip()
			    except OSError:
			        raise SystemExit(0)
			    if not backref_raw:
			        raise SystemExit(0)
			    backref = os.path.realpath(
			        backref_raw if os.path.isabs(backref_raw) else os.path.join(gitdir, backref_raw)
			    )
			    if backref != dot_git_real:
			        raise SystemExit(0)

			commondir_file = os.path.join(gitdir, "commondir")
			if os.path.isfile(commondir_file) and not os.path.islink(commondir_file):
			    try:
			        with open(commondir_file, encoding="utf-8", errors="replace") as handle:
			            common_raw = handle.read().strip()
			    except OSError:
			        common_raw = ""
			    commondir = os.path.realpath(
			        common_raw if os.path.isabs(common_raw) else os.path.join(gitdir, common_raw)
			    ) if common_raw else gitdir
			else:
			    commondir = gitdir

			if commondir != gitdir:
			    if os.path.dirname(gitdir) != os.path.join(commondir, "worktrees"):
			        raise SystemExit(0)
			    if not os.path.isfile(os.path.join(commondir, "HEAD")) or not os.path.isdir(
			        os.path.join(commondir, "objects")
			    ):
			        raise SystemExit(0)

			if touches_private(gitdir) or touches_private(commondir):
			    raise SystemExit(0)

			mounts = [gitdir]
			if os.path.isfile(commondir_file) and not os.path.islink(commondir_file):
			    mounts.append(commondir_file + ":ro")
			if os.path.isfile(gitdir_backref) and not os.path.islink(gitdir_backref):
			    mounts.append(gitdir_backref + ":ro")
			wt_hooks = os.path.join(gitdir, "hooks")
			if os.path.isdir(wt_hooks) and not os.path.islink(wt_hooks):
			    mounts.append(wt_hooks + ":ro")
			wt_cfg = os.path.join(gitdir, "config.worktree")
			if os.path.isfile(wt_cfg) and not os.path.islink(wt_cfg):
			    mounts.append(wt_cfg + ":ro")
			if commondir != gitdir and os.path.isdir(commondir):
			    mounts.append(commondir)
			if os.path.isdir(commondir):
			    hooks = os.path.join(commondir, "hooks")
			    if not os.path.exists(hooks) and not os.path.islink(hooks):
			        try:
			            os.makedirs(hooks, exist_ok=True)
			        except OSError:
			            pass
			    if os.path.isdir(hooks) and not os.path.islink(hooks):
			        mounts.append(hooks + ":ro")
			    cfg = os.path.join(commondir, "config")
			    if os.path.isfile(cfg) and not os.path.islink(cfg):
			        mounts.append(cfg + ":ro")
			for item in dict.fromkeys(mounts):
			    print(item)
		PY
		)
	fi
}

if [[ "${AGENT}" == "junie" ]]; then
	MOUNTS=(
		.
		"${JUNIE_HOME}"
		"${JUNIE_SHARE}:ro"
	)
	add_mount "${HOME}/.local/bin/junie" ":ro"
	add_junie_ro_mounts
	for session in "${DOT_JUNIE_RO}"/sessions/session-*; do
		[[ -e "${session}" ]] || continue
		this_project_session "${session##*/}" || continue
		if [[ -e "${JUNIE_HOME}/sessions/${session##*/}" &&
			! -L "${JUNIE_HOME}/sessions/${session##*/}" ]]; then
			continue
		fi
		MOUNTS+=("${session}:ro")
	done
else
	MOUNTS=(
		.
		"${GEMINI_HOME}"
	)
	if [[ -n "$(ls -A "${DOT_JUNIE_RO}" 2> /dev/null)" ]]; then
		add_junie_ro_mounts
	fi
	if [[ -n "$(ls -A "${DOT_GEMINI_RO}" 2> /dev/null)" ]]; then
		add_gemini_ro_mounts
	fi
	add_mount "${HOME}/.local/bin/agy" ":ro"
fi

if [[ "${UV_ON}" == 1 ]]; then
	add_mount "${HOME}/.local/bin/uv" ":ro"
	add_mount "${HOME}/.local/bin/uvx" ":ro"
	add_mount "${USER_UV}" ":ro"
	add_mount "${UV_CACHE_MERGED}" "${UV_CACHE_RO}"
	add_mount "${UV_TOOLS_MERGED}" "${UV_TOOLS_RO}"
fi
if [[ "${PNPM_ON}" == 1 ]]; then
	add_mount "${USER_FNM}" ":ro"
	add_mount "${PNPM_CACHE_MERGED}" "${PNPM_CACHE_RO}"
	add_mount "${PNPM_MERGED}" "${PNPM_RO}"
	add_mount "${PW_CACHE_MERGED}" "${PW_CACHE_RO}"
fi

# The project's own mounts from `.sbx/config.toml` follow the built-in ones.
if [[ ${#CUSTOM_MOUNTS[@]} -gt 0 ]]; then
	MOUNTS+=("${CUSTOM_MOUNTS[@]}")
fi

add_workspace_protection_mounts

# Only the variables a mounted tree needs reach the sandbox: with a switch off
# its paths are absent, which is what leaves `agent-init.sh` linking nothing from
# it. The resolved switches themselves always go, so the startup script knows
# which trees the sandbox was given.
ENVS=(
	--env "USER_HOME=${HOME}"
	--env "JB_IDE_RELAY_SECRET=${RELAY_SECRET}"
	--env "JB_IDE_PROJECT=${PWD}"
	--env "AGENT_SBX_UV=${UV_ON}"
	--env "AGENT_SBX_PNPM=${PNPM_ON}"
	--env "SBX_AGENT=${AGENT}"
)
if [[ "${AGENT}" == "junie" ]]; then
	ENVS+=(--env "JUNIE_HOME=${JUNIE_HOME}")
else
	ENVS+=(
		--env "GEMINI_HOME=${GEMINI_HOME}"
		--env "ANTIGRAVITY_GEMINI_DIR=${GEMINI_HOME}"
	)
fi
if [[ "${UV_ON}" == 1 ]]; then
	ENVS+=(
		--env "UV_PYTHON_INSTALL_DIR=${USER_UV}/python"
		--env "UV_TOOL_DIR=${UV_TOOLS_MERGED}"
		--env "UV_CACHE_DIR=${UV_CACHE_MERGED}"
	)
fi
if [[ "${PNPM_ON}" == 1 ]]; then
	ENVS+=(
		--env "PNPM_HOME=${PNPM_MERGED}"
		--env "AGENT_PNPM_STORE=${PNPM_MERGED}/store"
		--env "AGENT_PNPM_CACHE=${PNPM_CACHE_MERGED}"
		--env "PLAYWRIGHT_BROWSERS_PATH=${PW_CACHE_MERGED}"
	)
fi

# The provider and model the CLI runs with. `AGENT_SBX_PROVIDER` and
# `AGENT_SBX_MODEL` override them. Naming a provider other than the default
# drops the model pin with it, since the deepseek model belongs to that default:
# `AGENT_SBX_PROVIDER=` leaves the provider to the CLI, which is what makes the
# kit's credentials -- a `JUNIE_API_KEY` or a key the proxy injects -- the ones
# used.
if [[ "${AGENT}" == "junie" ]]; then
	PROVIDER="${AGENT_SBX_PROVIDER-ollama}"
	if [[ -n "${AGENT_SBX_MODEL+set}" ]]; then
		MODEL="${AGENT_SBX_MODEL}"
	elif [[ "${PROVIDER}" == "ollama" ]]; then
		MODEL="deepseek-v4.1-flash:cloud"
	else
		MODEL=""
	fi
else
	PROVIDER="${AGENT_SBX_PROVIDER-}"
	MODEL="${AGENT_SBX_MODEL-}"
fi
RUN_ARGS=(run --name "${SBX_NAME}" --kit "${SBX_COMMON_MIXIN}" --kit "${SBX_MIXIN}")
if [[ -n "${PROVIDER}" ]]; then
	RUN_ARGS+=(--provider "${PROVIDER}")
fi
if [[ -n "${MODEL}" ]]; then
	RUN_ARGS+=(--model "${MODEL}")
fi

if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
	exec sbx "${RUN_ARGS[@]}" \
	    "${ENVS[@]}" \
	    "${SBX_KIT}" \
	    "${MOUNTS[@]}" \
	    -- "${EXTRA_ARGS[@]}"
fi

exec sbx "${RUN_ARGS[@]}" \
    "${ENVS[@]}" \
    "${SBX_KIT}" \
    "${MOUNTS[@]}"
