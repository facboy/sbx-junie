#!/bin/sh
# Publish the host's JetBrains IDEs to Junie inside the sandbox: one loopback
# endpoint for the project this sandbox holds, plus the instance file Junie
# discovers, and a mirror of the IDE's built-in MCP server. `--watch` repeats
# the pass, so an IDE opened on the host after the sandbox started is picked up
# without restarting the sandbox; a bare run does it once. See "Relay
# architecture" in README.md, and the host steps in ../README.md.
#
# Invoked through `sh` so callers do not depend on execute bits. Endpoint pids
# are recorded under Junie Home and reuse is keyed by project, so nothing here matches on a command line unless it is about to
# signal a process.
set -u

# Startup commands run with a minimal environment: no $HOME, and nothing
# guarantees PATH names the tools below.
export PATH="${PATH:-/usr/local/bin:/usr/bin:/bin}"

# Junie's own state follows Junie Home, so the relay's bookkeeping does too.
junie_home="${JUNIE_HOME:-/home/agent/.junie}"
records_dir="$junie_home/jb-ide-relay"
watcher_pidfile="$junie_home/jb-ide-relay.pid"

# The instance directory does NOT follow Junie Home: the CLI resolves it from
# the `junie.instances.dir` system property, else `user.home/.junie/instances`,
# and never consults JUNIE_HOME. Publishing under Junie Home therefore leaves
# `/ide` reporting no IDE whenever JUNIE_HOME is set, so this names the path the
# CLI reads. JB_IDE_INSTANCES_DIR tracks a `-Djunie.instances.dir` override.
instances_dir="${JB_IDE_INSTANCES_DIR:-/home/agent/.junie/instances}"
host_dir="${JB_IDE_HOST_DIR:-}"
ide_host="${JB_IDE_HOST:-host.docker.internal}"
relay_port="${JB_IDE_RELAY_PORT:-27183}"
relay_span="${JB_IDE_RELAY_PORT_SPAN:-20}"
if [ -n "${JB_IDE_ENDPOINT:-}" ]; then
	endpoint="$JB_IDE_ENDPOINT"
elif [ -f "/home/agent/.local/bin/jb-ide-relay-endpoint.py" ]; then
	endpoint="/home/agent/.local/bin/jb-ide-relay-endpoint.py"
else
	endpoint="/usr/local/share/agent-sbx/jb-ide-relay-endpoint.py"
fi
interval="${JB_IDE_WATCH_INTERVAL:-10}"

# The field separator of the lists below, held in a variable so neither the `IFS`
# value nor a pattern depends on an invisible byte in this file. A formatter, an
# editor's trailing-whitespace pass, or a copy through a JSON string turns a
# literal tab into spaces or a `t`; the digest patterns would then match nothing
# and the stale-endpoint pass would kill every live endpoint on every tick.
tab=$(printf '\t')

# The secret `agent-sbx.sh` provisioned this sandbox with, for the project it
# holds. Every preamble carries it, and the host daemon splices a connection only
# when it matches the project of the IDE the digest names -- which is what stops
# one sandbox from reaching another project's IDE on the shared loopback port.
# Handed to the endpoints through the environment so it stays out of the process
# list. Absent, this publishes nothing: a preamble without it is refused.
secret="${JB_IDE_RELAY_SECRET:-}"

watch=0
case "${1:-}" in
--watch) watch=1 ;;
esac

command -v python3 >/dev/null 2>&1 || exit 0
[ -f "$endpoint" ] || exit 0
if [ -z "$secret" ]; then
	echo "jb-ide-relay: JB_IDE_RELAY_SECRET is unset, so the host daemon" \
		"would refuse every preamble: start the sandbox through agent-sbx.sh" >&2
	exit 0
fi
export JB_IDE_RELAY_SECRET="$secret"

# The sandbox's own project is its writable workspace mount, which `sbx create`
# places at the host's path. A host IDE can have several projects open, one
# instance file each, and Junie picks an IDE by project path -- so an instance
# file for any other project would offer it an IDE with a different project
# open. JB_IDE_PROJECT wins when set, for a project mounted elsewhere.
sandbox_project="${JB_IDE_PROJECT:-}"
if [ -z "$sandbox_project" ]; then
	while read -r _ mount_point mount_type mount_options _; do
		[ "$mount_type" = virtiofs ] || continue
		case ",$mount_options," in *,ro,*) continue ;; esac
		case "$mount_point" in /etc/*) continue ;; esac
		[ -d "$mount_point" ] || continue
		sandbox_project=$mount_point
		break
	done </proc/mounts
fi
[ -n "$sandbox_project" ] || sandbox_project=$PWD

# Locate the host's instance directory. `sbx create` mounts an extra read-only
# workspace at the path the host named, so this arrives as the host's own
# `$HOME/.junie/instances`. JB_IDE_HOST_DIR wins when set. That directory is
# empty until the IDE plugin first runs, so a mount without instance files is
# still the one wanted; the sandbox's own project is excluded by path.
find_host_dir() {
	[ -n "${JB_IDE_HOST_DIR:-}" ] && { printf '%s\n' "$JB_IDE_HOST_DIR"; return 0; }
	while read -r _ mount_point mount_type mount_options _; do
		[ "$mount_type" = virtiofs ] || continue
		case ",$mount_options," in *,ro,*) ;; *) continue ;; esac
		case "$mount_point" in /etc/*) continue ;; esac
		[ "$mount_point" = "$sandbox_project" ] && continue
		[ -d "$mount_point" ] || continue
		printf '%s\n' "$mount_point"
		return 0
	done </proc/mounts
	return 1
}

# The value following flag $1 on the argv fed through stdin, one argument per
# line.
argument_after() {
	awk -v want="$1" 'previous == want { print; exit } { previous = $0 }'
}

# Whether pid $1 is still the endpoint this script started for `$2` -- a port for
# the RPC and MCP kinds, a socket path for `pair` -- digest $3, of kind $4 (one of
# `rpc`, `mcp`, `pair`). A recorded pid can be handed to an unrelated process
# once its endpoint dies -- and to another endpoint of this script, which would
# leave the record naming a mirror that was never started -- so the arguments it
# was started with are what confirm it, not the binary alone.
is_our_endpoint() {
	endpoint_pid=$1
	endpoint_address=$2
	endpoint_digest=$3
	endpoint_kind=$4
	[ -r "/proc/$endpoint_pid/cmdline" ] || return 1
	endpoint_argv=$(tr '\0' '\n' <"/proc/$endpoint_pid/cmdline" 2>/dev/null) || return 1
	case $endpoint_argv in
	*'jb-ide-relay-endpoint.py'*) ;;
	*) return 1 ;;
	esac
	[ "$(printf '%s\n' "$endpoint_argv" | argument_after --digest)" = "$endpoint_digest" ] || return 1
	case $endpoint_kind in
	pair)
		[ "$(printf '%s\n' "$endpoint_argv" | argument_after --unix)" = "$endpoint_address" ] || return 1
		printf '%s\n' "$endpoint_argv" | grep -qx -- '--pair' || return 1
		;;
	mcp)
		[ "$(printf '%s\n' "$endpoint_argv" | argument_after --port)" = "$endpoint_address" ] || return 1
		printf '%s\n' "$endpoint_argv" | grep -qx -- '--mcp' || return 1
		;;
	*)
		[ "$(printf '%s\n' "$endpoint_argv" | argument_after --port)" = "$endpoint_address" ] || return 1
		printf '%s\n' "$endpoint_argv" | grep -qx -- '--mcp' && return 1
		printf '%s\n' "$endpoint_argv" | grep -qx -- '--pair' && return 1
		;;
	esac
	return 0
}

# Register, update, or clear the host JetBrains IDE's filtered MCP mirror in
# Antigravity's mcp_config.json (`jetbrains-ide`), preserving any existing
# servers such as `mcp-gateway`.
sync_antigravity_mcp_config() {
	mcp_config="${JB_IDE_MCP_CONFIG:-}"
	if [ -z "$mcp_config" ]; then
		if [ -n "${GEMINI_HOME:-}" ]; then
			mcp_config="$GEMINI_HOME/config/mcp_config.json"
		elif [ -d "${HOME:-/home/agent}/.gemini" ] || [ -L "${HOME:-/home/agent}/.gemini" ]; then
			mcp_config="${HOME:-/home/agent}/.gemini/config/mcp_config.json"
		fi
	fi
	[ -n "$mcp_config" ] || return 0

	active_port=""
	if [ "${1:-}" != "clear" ] && [ -d "$records_dir" ]; then
		for record in "$records_dir"/mcp-*; do
			[ -f "$record" ] || continue
			read -r recorded_port endpoint_pid <"$record" || true
			digest=${record##*/mcp-}
			if [ -n "${recorded_port:-}" ] && [ -n "${endpoint_pid:-}" ] &&
				kill -0 "$endpoint_pid" 2>/dev/null &&
				is_our_endpoint "$endpoint_pid" "$recorded_port" "$digest" mcp; then
				active_port="$recorded_port"
				break
			fi
		done
	fi

	python3 - "$mcp_config" "${active_port:-}" <<-'PY'
		import json, os, sys

		cfg_path, port = sys.argv[1], sys.argv[2]
		if not port and not os.path.exists(cfg_path):
		    raise SystemExit(0)
		try:
		    with open(cfg_path) as handle:
		        data = json.load(handle)
		    if not isinstance(data, dict):
		        data = {}
		except Exception:
		    data = {}

		servers = data.get("mcpServers")
		if not isinstance(servers, dict):
		    servers = {}

		changed = False
		if port:
		    want = {"serverUrl": "http://localhost:%s/stream" % port}
		    if servers.get("jetbrains-ide") != want:
		        servers["jetbrains-ide"] = want
		        data["mcpServers"] = servers
		        changed = True
		else:
		    if "jetbrains-ide" in servers:
		        servers.pop("jetbrains-ide", None)
		        data["mcpServers"] = servers
		        changed = True

		if not changed:
		    raise SystemExit(0)

		os.makedirs(os.path.dirname(cfg_path) or ".", exist_ok=True)
		tmp_path = "%s.tmp.%d" % (cfg_path, os.getpid())
		with open(tmp_path, "w") as handle:
		    json.dump(data, handle, indent=2)
		    handle.write("\n")
		os.replace(tmp_path, cfg_path)
	PY
}

host_dir=$(find_host_dir 2>/dev/null) || host_dir=""

mkdir -p "$instances_dir" "$records_dir"
relays=$(mktemp)
wanted=$(mktemp)
pairs=$(mktemp)
paircandidates=$(mktemp)
remote_instances=$(mktemp)

# The watcher's pidfile names that process only while it runs. Left behind, a
# `SIGTERM` would have the next start read a pid some later process happened to
# hold. Defined here so the one exit trap below can clean it up from any exit.
release_watcher_pidfile() {
	if [ -n "${sleeper:-}" ]; then
		kill "$sleeper" 2>/dev/null
	fi
	[ -r "$watcher_pidfile" ] || return 0
	read -r recorded <"$watcher_pidfile" || true
	[ "${recorded:-}" = "$$" ] || return 0
	rm -f "$watcher_pidfile"
}
trap 'rm -f "$relays" "$wanted" "$pairs" "$paircandidates" "$remote_instances"; release_watcher_pidfile' EXIT

# The protocol version the daemon must speak for the MCP preambles to be
# answered. A daemon that does not know them closes those connections silently,
# which reads as a dead port, so its absence is reported rather than left to look
# like an IDE that is down. A daemon below this also lacks the secret check, and
# would splice any project a caller names.
required_daemon_version=4

# Without the daemon there is nothing to dial, so nothing is published and the
# sandbox is left as it was found.
daemon_healthy() {
	reply=$(python3 -c '
import socket, sys
try:
    conn = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
    conn.sendall(b"JUNIE-RELAY 1 health\n")
    sys.stdout.write(conn.recv(64).decode("ascii", "replace"))
except Exception:
    pass' "$ide_host" "$relay_port" 2>/dev/null)
	case $reply in
	'JUNIE-RELAY 1 ok'*) return 0 ;;
	esac
	return 1
}

# The protocol version the daemon reports, or nothing when it answers without
# one. Only a daemon that names a version is new enough to answer the preambles
# below, so this is what tells the two apart.
daemon_version() {
	reply=$(python3 -c '
import socket, sys
try:
    conn = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
    conn.sendall(b"JUNIE-RELAY 1 health\n")
    sys.stdout.write(conn.recv(64).decode("ascii", "replace"))
except Exception:
    pass' "$ide_host" "$relay_port" 2>/dev/null)
	case $reply in
	'JUNIE-RELAY 1 ok '*) printf '%s' "${reply#JUNIE-RELAY 1 ok }" ;;
	esac
}

# Set once per run, so a daemon that needs restarting is named in the log rather
# than reported on every tick.
stale_daemon_reported=0

# The pair socket this script publishes for digest $1. Short by necessity: an
# AF_UNIX path is bounded at about a hundred bytes, and the per-project state
# directory is already longer than that, so this sits beside the other session
# sockets under /tmp rather than in the records directory.
pair_path_for_digest() {
	printf '%s/jb-ide-pair-%s.sock\n' "${JB_IDE_PAIR_DIR:-/tmp}" "$1"
}

# Echo "<address> <pid>" for an endpoint already running for digest $1 of kind
# $2, or nothing. An address is a port for `rpc` and `mcp`, and the socket path
# for `pair`. The record is the fast path, but it is only a file: one lost, or
# one a restart left naming a pid this boot gave to another process, would
# otherwise have the next pass start a second endpoint that cannot bind the port
# the first one still holds.
endpoint_for_digest() {
	endpoint_digest=$1
	endpoint_kind=${2:-rpc}
	for entry in /proc/[0-9]*; do
		endpoint_pid=${entry#/proc/}
		[ -r "/proc/$endpoint_pid/cmdline" ] || continue
		endpoint_argv=$(tr '\0' '\n' <"/proc/$endpoint_pid/cmdline" 2>/dev/null) || continue
		case $endpoint_argv in
		*'jb-ide-relay-endpoint.py'*) ;;
		*) continue ;;
		esac
		[ "$(printf '%s\n' "$endpoint_argv" | argument_after --digest)" = "$endpoint_digest" ] || continue
		if [ "$endpoint_kind" = pair ]; then
			printf '%s\n' "$endpoint_argv" | grep -qx -- '--pair' || continue
			endpoint_address=$(printf '%s\n' "$endpoint_argv" | argument_after --unix)
		else
			printf '%s\n' "$endpoint_argv" | grep -qx -- '--pair' && continue
			if [ "$endpoint_kind" = mcp ]; then
				printf '%s\n' "$endpoint_argv" | grep -qx -- '--mcp' || continue
			else
				printf '%s\n' "$endpoint_argv" | grep -qx -- '--mcp' && continue
			fi
			endpoint_address=$(printf '%s\n' "$endpoint_argv" | argument_after --port)
		fi
		[ -n "$endpoint_address" ] || continue
		printf '%s %s\n' "$endpoint_address" "$endpoint_pid"
		return 0
	done
	return 1
}

# The IDE's built-in MCP port, as "<outcome> [port]". The daemon resolves it by
# asking the plugin over the RPC relay, and answers with one of:
#
#   port <n>  the plugin named a port to mirror
#   none      the plugin answered without a built-in server
#   gone      no instance file names the digest, so that IDE is not running
#   unknown   the plugin did not answer, or answered unusably
#
# `none` and `gone` free a mirror the caller holds -- the port is the IDE's, and
# nothing will use it again. `unknown` must not: a momentary RPC failure answers
# the same way, and tearing down a working mirror for it would drop the IDE MCP
# connection until the next pass rebuilt it.
mcp_port_for_digest() {
	# The secret comes from the environment this script exported, not from an
	# argument: any local process can read a process list, which is how
	# `is_our_endpoint` identifies an endpoint.
	reply=$(python3 -c '
import os, socket, sys
try:
    conn = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
    preamble = "JUNIE-RELAY 1 mcp-port %s %s\n" % (
        sys.argv[3], os.environ["JB_IDE_RELAY_SECRET"])
    conn.sendall(preamble.encode())
    sys.stdout.write(conn.recv(64).decode("ascii", "replace"))
except Exception:
    pass' "$ide_host" "$relay_port" "$1" 2>/dev/null)
	case $reply in
	'JUNIE-RELAY 1 mcp-port '*) reply=${reply#JUNIE-RELAY 1 mcp-port } ;;
	*) printf 'unknown\n' ; return 0 ;;
	esac
	case $reply in
	none|gone) printf '%s\n' "$reply" ;;
	*[!0-9]*|'') printf 'unknown\n' ;;
	*) printf 'port %s\n' "$reply" ;;
	esac
}

# Stop the mirror for digest $1 and drop its record, freeing the port the IDE no
# longer serves. A record whose pid is gone or is not an endpoint of ours is
# removed without a signal.
stop_mcp_mirror() {
	record="$records_dir/mcp-$1"
	[ -f "$record" ] || return 0
	read -r recorded_port endpoint_pid <"$record" || true
	if [ -n "${endpoint_pid:-}" ] &&
		is_our_endpoint "$endpoint_pid" "${recorded_port:-}" "$1" mcp; then
		kill "$endpoint_pid" 2>/dev/null
	fi
	rm -f "$record"
}

# Echo "<relay_port> <relay_pid>" for an endpoint serving project digest $1,
# reusing one an earlier pass left running. An endpoint's identity is its digest,
# not its port: every endpoint dials the same fixed host port, so two endpoints
# for different projects are told apart only by the preamble they send, and the
# record is keyed by digest. Starting one binds the next free port: the endpoint
# writes its record only once it is listening, so a port another process holds is
# detected by that bind failing rather than by guessing at what runs there.
relay_for_digest() {
	digest=$1
	record="$records_dir/$digest"

	if [ -f "$record" ]; then
		read -r recorded_port recorded_pid <"$record" || true
		if [ -n "${recorded_pid:-}" ] && kill -0 "$recorded_pid" 2>/dev/null &&
			is_our_endpoint "$recorded_pid" "${recorded_port:-}" "$digest" rpc; then
			printf '%s %s\n' "$recorded_port" "$recorded_pid"
			return 0
		fi
		rm -f "$record"
	fi

	if found=$(endpoint_for_digest "$digest" rpc); then
		set -- $found
		printf '%s %s\n' "$1" "$2" >"$record"
		printf '%s %s\n' "$1" "$2"
		return 0
	fi

	offset=0
	while [ "$offset" -le "$relay_span" ]; do
		candidate=$((relay_port + offset))
		offset=$((offset + 1))

		# Cleared first so that a record left by an endpoint that has since died
		# cannot be mistaken for this attempt's successful bind.
		rm -f "$record"

		# setsid so the endpoint outlives this script and can be signalled as
		# its own process group. The secret reaches the endpoint through the
		# exported environment, not argv, which any local process can read.
		setsid python3 "$endpoint" --port "$candidate" --digest "$digest" \
			--host "$ide_host" --host-port "$relay_port" \
			--record "$record" >/dev/null 2>&1 &

		# The endpoint writes its record only after a successful bind, so this
		# waits for the file rather than for a guessed startup delay.
		waited=0
		while [ "$waited" -lt 30 ] && [ ! -s "$record" ]; do
			sleep 0.1
			waited=$((waited + 1))
		done
		if [ -s "$record" ]; then
			read -r bound_port bound_pid <"$record"
			printf '%s %s\n' "$bound_port" "$bound_pid"
			return 0
		fi
	done
	return 1
}

# Echo "<port> <pid>" for an endpoint mirroring project digest $1's built-in MCP
# server, which the IDE serves on port $2. The port is the IDE's own rather than
# one of ours: the CLI resolves it over the RPC relay and then dials
# localhost:<port> itself, so the mirror has to hold that exact port. The IDE
# picks a new one when it restarts, so a record naming any other port is dropped
# -- and its endpoint killed, which unbinds the port the old IDE left behind --
# before the new bind. One already bound to the port the IDE serves now is kept.
relay_mcp_for_digest() {
	digest=$1
	mcp_port=$2
	record="$records_dir/mcp-$digest"

	if [ -f "$record" ]; then
		read -r recorded_port recorded_pid <"$record" || true
		if [ -n "${recorded_pid:-}" ] && kill -0 "$recorded_pid" 2>/dev/null &&
			is_our_endpoint "$recorded_pid" "${recorded_port:-}" "$digest" mcp; then
			if [ "$recorded_port" = "$mcp_port" ]; then
				printf '%s %s\n' "$recorded_port" "$recorded_pid"
				return 0
			fi
			kill "$recorded_pid" 2>/dev/null
		fi
		rm -f "$record"
	fi

	if found=$(endpoint_for_digest "$digest" mcp); then
		set -- $found
		if [ "$1" = "$mcp_port" ]; then
			printf '%s %s\n' "$1" "$2" >"$record"
			printf '%s %s\n' "$1" "$2"
			return 0
		fi
		# Mirroring the port the IDE served before it restarted: nothing will
		# use it again, and the bind below needs it back.
		kill "$2" 2>/dev/null
	fi

	setsid python3 "$endpoint" --port "$mcp_port" --digest "$digest" --mcp \
		--host "$ide_host" --host-port "$relay_port" \
		--record "$record" >/dev/null 2>&1 &

	waited=0
	while [ "$waited" -lt 30 ] && [ ! -s "$record" ]; do
		sleep 0.1
		waited=$((waited + 1))
	done
	if [ -s "$record" ]; then
		read -r bound_port bound_pid <"$record"
		printf '%s %s\n' "$bound_port" "$bound_pid"
		return 0
	fi
	return 1
}

# Ensure the pair socket the CLI dials for digest $1 exists, for the host socket
# path $2. The plugin's socket is a path on the host, so nothing in the sandbox
# can dial it: this binds a sandbox path and the daemon's `pair` preamble splices
# it to the plugin's own. Echoes the sandbox path, which is what the published
# instance file names.
relay_pair_for_digest() {
	digest=$1
	record="$records_dir/pair-$digest"
	path=$(pair_path_for_digest "$digest")

	if [ -f "$record" ]; then
		read -r recorded_path recorded_pid <"$record" || true
		if [ -n "${recorded_pid:-}" ] && kill -0 "$recorded_pid" 2>/dev/null &&
			is_our_endpoint "$recorded_pid" "${recorded_path:-}" "$digest" pair; then
			printf '%s\n' "$recorded_path"
			return 0
		fi
		rm -f "$record"
	fi

	if found=$(endpoint_for_digest "$digest" pair); then
		set -- $found
		printf '%s %s\n' "$1" "$2" >"$record"
		printf '%s\n' "$1"
		return 0
	fi

	# Cleared first, so a record left by an endpoint that has since died cannot
	# be mistaken for this attempt's successful bind.
	rm -f "$record"
	setsid python3 "$endpoint" --unix "$path" --digest "$digest" --pair \
		--host "$ide_host" --host-port "$relay_port" \
		--record "$record" >/dev/null 2>&1 &

	waited=0
	while [ "$waited" -lt 30 ] && [ ! -s "$record" ]; do
		sleep 0.1
		waited=$((waited + 1))
	done
	if [ -s "$record" ]; then
		read -r bound_path bound_pid <"$record"
		printf '%s\n' "$bound_path"
		return 0
	fi
	return 1
}

# Stop the pair bridge for digest $1 and drop its record, with the socket file
# it bound. Named by a record whose pid is gone or is not an endpoint of ours is
# removed without a signal.
stop_pair_bridge() {
	record="$records_dir/pair-$1"
	[ -f "$record" ] || return 0
	read -r recorded_path endpoint_pid <"$record" || true
	if [ -n "${endpoint_pid:-}" ] &&
		is_our_endpoint "$endpoint_pid" "${recorded_path:-}" "$1" pair; then
		kill "$endpoint_pid" 2>/dev/null
		rm -f "$recorded_path"
	fi
	rm -f "$record"
}

fetch_daemon_instances() {
	python3 -c '
import os, socket, sys
try:
    conn = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
    conn.sendall(("JUNIE-RELAY 1 instances %s\n" % os.environ["JB_IDE_RELAY_SECRET"]).encode("ascii"))
    buf = bytearray()
    while len(buf) < (4 << 20):
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if b"\n" in chunk:
            break
    line = bytes(buf).split(b"\n", 1)[0].rstrip(b"\r")
    prefix = b"JUNIE-RELAY 1 instances "
    if line.startswith(prefix):
        sys.stdout.buffer.write(line[len(prefix):])
    else:
        sys.stdout.write("[]")
except Exception:
    sys.stdout.write("[]")' "$ide_host" "$relay_port" 2>/dev/null
}

# One pass over the host's instance files (or daemon `instances` on v5+). Returns
# early rather than exiting when the daemon is down, so that a watcher retries it
# on the next tick.
relay_pass() {
	if ! daemon_healthy; then
		sync_antigravity_mcp_config clear
		return 0
	fi

	# A daemon below the required version spliced the digest alone, so a
	# preamble carrying a secret reaches it as a bare digest and one without a
	# secret would reach any project a caller named. Publish nothing against it,
	# and say why once rather than leaving it to look like an IDE that is down.
	version=$(daemon_version)
	case "${version:-}" in
	''|*[!0-9]*) version=1 ;;
	esac
	if [ "$version" -lt "$required_daemon_version" ]; then
		if [ "$stale_daemon_reported" = 0 ]; then
			stale_daemon_reported=1
			echo "jb-ide-relay: the host jb-ide-relayd speaks protocol" \
				"$version, this relay needs $required_daemon_version:" \
				"it has no secret check, so nothing is relayed until it is" \
				"restarted" >&2
		fi
		sync_antigravity_mcp_config clear
		return 0
	fi
	if [ "$version" -lt 5 ] && { [ -z "$host_dir" ] || [ ! -d "$host_dir" ]; }; then
		sync_antigravity_mcp_config clear
		return 0
	fi

	: >"$relays"
	: >"$wanted"
	: >"$pairs"
	: >"$paircandidates"
	if [ "$version" -ge 5 ]; then
		fetch_daemon_instances >"$remote_instances"
	else
		: >"$remote_instances"
	fi

	# The instances naming this sandbox's own project, as "<digest>\t<path>"
	# lines: tab-separated so a project path with spaces stays one field.
	python3 - "$host_dir" "$sandbox_project" "$remote_instances" "$version" <<-'PY' >"$wanted"
		import glob, hashlib, json, os, sys

		host_dir, sandbox_project, remote_path, version = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
		sandbox_root = os.path.realpath(sandbox_project)

		if version >= 5:
		    try:
		        with open(remote_path) as handle:
		            entries = json.load(handle)
		    except Exception:
		        entries = []
		    for info in entries if isinstance(entries, list) else []:
		        if not isinstance(info, dict):
		            continue
		        project = info.get("project_path")
		        if not isinstance(project, str):
		            continue
		        resolved = os.path.realpath(project)
		        if resolved != sandbox_root and not resolved.startswith(sandbox_root + os.sep):
		            continue
		        print(hashlib.md5(project.encode()).hexdigest(), project, sep="\t")
		else:
		    for source in sorted(glob.glob(os.path.join(host_dir, "*.json"))):
		        try:
		            with open(source) as handle:
		                project = json.load(handle).get("project_path")
		        except Exception:
		            continue
		        if not isinstance(project, str):
		            continue
		        resolved = os.path.realpath(project)
		        if resolved != sandbox_root and not resolved.startswith(sandbox_root + os.sep):
		            continue
		        print(hashlib.md5(project.encode()).hexdigest(), project, sep="\t")
	PY

	while IFS="$tab" read -r digest project; do
		[ -n "$digest" ] || continue
		grep -q "^$digest$tab" "$relays" && continue

		if relay=$(relay_for_digest "$digest"); then
			# `relay` is "<port> <pid>"; split it so the record is tab-separated
			# throughout and a project path with spaces stays one field.
			set -- $relay
			printf '%s\t%s\t%s\t%s\n' "$digest" "$project" "$1" "$2" >>"$relays"
		fi
	done <"$wanted"

	# The built-in MCP server, on the port the IDE chose rather than one named
	# here: the CLI dials localhost:<port> for it, so the mirror binds that port.
	# Asked every pass, since the IDE picks a new port when it restarts, and the
	# mirror drops the listener it left on the old one. An outcome that frees the
	# port -- `none` or `gone` -- stops the mirror, so one is not held for the
	# IDE's port after the IDE gave it up.
	while IFS="$tab" read -r digest project; do
		[ -n "$digest" ] || continue
		resolution=$(mcp_port_for_digest "$digest")
		set -- $resolution
		case "${1:-}" in
		port) relay_mcp_for_digest "$digest" "$2" >/dev/null || true ;;
		none|gone) stop_mcp_mirror "$digest" ;;
		esac
	done <"$wanted"

	# The pair socket the CLI dials for its session token. The plugin names a host
	# path, which nothing in the sandbox can reach, so a sandbox socket is bound
	# here and the published instance file names that instead. A project whose IDE
	# publishes none is left alone: a plugin below schema 3 puts its token in the
	# file, and the CLI falls back to it.
	python3 - "$host_dir" "$sandbox_project" "$relays" "$remote_instances" "$version" <<-'PY' >"$paircandidates"
		import glob, hashlib, json, os, sys

		host_dir, sandbox_project, relays_path, remote_path, version = (
		    sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]))
		sandbox_root = os.path.realpath(sandbox_project)

		served = set()
		with open(relays_path) as handle:
		    for line in handle:
		        served.add(line.split("\t", 1)[0])

		if version >= 5:
		    try:
		        with open(remote_path) as handle:
		            entries = json.load(handle)
		    except Exception:
		        entries = []
		    for info in entries if isinstance(entries, list) else []:
		        if not isinstance(info, dict):
		            continue
		        project = info.get("project_path")
		        if not isinstance(project, str):
		            continue
		        digest = hashlib.md5(project.encode()).hexdigest()
		        if digest not in served:
		            continue
		        if info.get("has_pair_socket"):
		            print(digest)
		else:
		    newest = {}
		    for source in sorted(glob.glob(os.path.join(host_dir, "*.json"))):
		        try:
		            with open(source) as handle:
		                info = json.load(handle)
		            project = info["project_path"]
		            port = int(info["port"])
		        except Exception:
		            continue
		        if not isinstance(project, str):
		            continue
		        resolved = os.path.realpath(project)
		        if resolved != sandbox_root and not resolved.startswith(sandbox_root + os.sep):
		            continue
		        digest = hashlib.md5(project.encode()).hexdigest()
		        if digest not in served:
		            continue
		        path = info.get("pair_socket")
		        if not isinstance(path, str) or not path:
		            continue
		        stamp = (os.stat(source).st_mtime, port)
		        if digest not in newest or stamp > newest[digest]:
		            newest[digest] = stamp
		    for digest in newest:
		        print(digest)
	PY

	while IFS= read -r digest; do
		[ -n "$digest" ] || continue
		pair_path=$(relay_pair_for_digest "$digest") || true
		[ -n "${pair_path:-}" ] || continue
		printf '%s\t%s\n' "$digest" "$pair_path" >>"$pairs"
	done <"$paircandidates"

	# A pair bridge for a project the sandbox no longer has open is stopped, so a
	# long-running watcher does not leave sockets behind.
	for record in "$records_dir"/pair-*; do
		[ -f "$record" ] || continue
		digest=${record##*/pair-}
		grep -q "^$digest$tab" "$pairs" && continue
		stop_pair_bridge "$digest"
	done

	# Stop endpoints for projects the sandbox no longer has open, so that a
	# watcher left running for a long time does not accumulate bound ports. An
	# MCP record is keyed "mcp-<digest>", so both kinds name the same project
	# and both are kept while that project is open.
	for record in "$records_dir"/*; do
		[ -f "$record" ] || continue
		name=${record##*/}
		case $name in
		pair-*) continue ;;
		esac
		digest=${name#mcp-}
		grep -q "^$digest$tab" "$wanted" && continue
		# The record is "<port> <pid>"; the pid is the field to signal.
		read -r recorded_port endpoint_pid <"$record" || true
		case $name in
		mcp-*) kind=mcp ;;
		*) kind=rpc ;;
		esac
		if [ -n "${endpoint_pid:-}" ] &&
			is_our_endpoint "$endpoint_pid" "${recorded_port:-}" "$digest" "$kind"; then
			kill "$endpoint_pid" 2>/dev/null
		fi
		rm -f "$record"
	done

	python3 - "$host_dir" "$instances_dir" "$relays" "$pairs" "$remote_instances" "$version" <<-'PY'
		import glob, hashlib, json, os, sys

		host_dir, instances_dir, relays_path, pairs_path, remote_path, version = (
		    sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], int(sys.argv[6]))

		# "<digest>\t<project_path>\t<relay_port>\t<relay_pid>", one line each.
		served = {}
		with open(relays_path) as handle:
		    for line in handle:
		        digest, project, relay_port, relay_pid = line.split("\t", 3)
		        served[digest] = (int(relay_port), int(relay_pid))

		newest = {}
		if version >= 5:
		    try:
		        with open(remote_path) as handle:
		            entries = json.load(handle)
		    except Exception:
		        entries = []
		    for info in entries if isinstance(entries, list) else []:
		        if not isinstance(info, dict):
		            continue
		        project = info.get("project_path")
		        if not isinstance(project, str):
		            continue
		        digest = hashlib.md5(project.encode()).hexdigest()
		        if digest not in served:
		            continue
		        info.pop("has_pair_socket", None)
		        newest[digest] = ((0, 0), info)
		else:
		    # Index the file to publish per digest, taking the one the host daemon
		    # resolves that digest to -- the newest file naming the project, tie-broken
		    # by port -- since that is the IDE the connection is spliced to. The CLI
		    # authenticates with the token published here, so a token from any other
		    # file is one that IDE refuses: an IDE with the project open twice is what
		    # produced the 401 this avoids. Keying by digest rather than by path still
		    # leaves one file per project, even when the host has it open in two IDEs.
		    for source in sorted(glob.glob(os.path.join(host_dir, "*.json"))):
		        try:
		            with open(source) as handle:
		                info = json.load(handle)
		            port = int(info["port"])
		            if not 1 <= port <= 65535:
		                continue
		            digest = hashlib.md5(info["project_path"].encode()).hexdigest()
		        except Exception:
		            continue
		        if digest not in served:
		            continue
		        stamp = (os.stat(source).st_mtime, port)
		        if digest not in newest or stamp > newest[digest][0]:
		            newest[digest] = (stamp, info)

		# The pair socket to publish per digest, which is the sandbox-side one the
		# bridge bound rather than the host path the plugin named: that path names
		# nothing inside this sandbox, and the CLI dials it for its session token.
		bridged = {}
		with open(pairs_path) as handle:
		    for line in handle:
		        digest, path = line.rstrip("\n").split("\t", 1)
		        bridged[digest] = path

		current = {}
		for digest, (_, info) in newest.items():
		    info["port"], info["pid"] = served[digest]
		    if digest in bridged:
		        info["pair_socket"] = bridged[digest]
		    else:
		        # Published without one, the CLI reads the token from the file, which
		        # is how a plugin below schema 3 still authenticates.
		        info.pop("pair_socket", None)
		    current[digest] = info

		# Instance files are named <md5(project_path)>_<pid>.json. A file is stale
		# when its digest is not served -- the project is not this sandbox's -- or
		# when it names an older endpoint pid than the one serving it. Either
		# leaves the CLI an endpoint it reads as a live IDE for the wrong project.
		for existing in glob.glob(os.path.join(instances_dir, "*.json")):
		    name = os.path.basename(existing)
		    digest, _, suffix = name.partition("_")
		    if len(digest) != 32 or not suffix.endswith(".json"):
		        continue
		    if digest in current and name == "%s_%d.json" % (digest, current[digest]["pid"]):
		        continue
		    os.remove(existing)

		for name, info in (("%s_%d.json" % (d, i["pid"]), i) for d, i in current.items()):
		    with open(os.path.join(instances_dir, name), "w") as handle:
		        json.dump(info, handle)
	PY
	sync_antigravity_mcp_config
}

relay_pass

[ "$watch" = 1 ] || exit 0

# Whether pid $1 is this script's watcher: the shell running it with `--watch`.
# A pid this boot reissued to another process reads as alive, so the command line
# is what confirms it, as `is_our_endpoint` confirms an endpoint record.
is_our_watcher() {
	[ -r "/proc/$1/cmdline" ] || return 1
	watcher_argv=$(tr '\0' '\n' <"/proc/$1/cmdline" 2>/dev/null) || return 1
	case $watcher_argv in
	*'jb-ide-relay.sh'*) ;;
	*) return 1 ;;
	esac
	printf '%s\n' "$watcher_argv" | grep -qx -- '--watch'
}

# One watcher per sandbox: a second start finds the first alive and leaves it be.
if [ -r "$watcher_pidfile" ]; then
	read -r existing <"$watcher_pidfile" || true
	if [ -n "${existing:-}" ] && is_our_watcher "$existing"; then
		exit 0
	fi
fi

# The file names this process only while it runs, and the exit trap above drops
# it. Left behind, a `SIGTERM` would have the next start read a pid some later
# process happened to hold.
trap 'exit 0' INT TERM HUP

printf '%s\n' "$$" >"$watcher_pidfile"

# `wait` rather than a foreground `sleep`: a shell defers a trap until the
# command in front of it returns, so a foreground `sleep` would hold the exit
# trap -- and the pidfile -- for the rest of the interval.
while :; do
	sleep "$interval" &
	sleeper=$!
	wait "$sleeper"
	relay_pass
done
