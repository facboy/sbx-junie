#!/bin/sh
umask 022

# The home every link below lands in. `sh` expands `~` from `$HOME`, and a
# startup command can run without one: the links would then be made in a literal
# `~` directory in the working directory, where the entrypoint never looks. The
# sandbox's user is this one either way, so its home is the fallback.
home="${HOME:-/home/agent}"

mkdir -p "${home}/.local/share/" "${home}/.local/bin/"

if [ -d /usr/local/share/agent-sbx ]; then
	for src in /usr/local/share/agent-sbx/*; do
		[ -f "$src" ] || continue
		target="${home}/.local/bin/${src##*/}"
		if [ ! -e "$target" ] || [ ! "$target" -ef "$src" ]; then
			/usr/bin/ln -sf "$src" "$target"
		fi
	done
fi

if [ -n "${USER_HOME:-}" ] && [ -e "${USER_HOME}/.local/share/junie" ]; then
	/usr/bin/ln -sfn "${USER_HOME}/.local/share/junie" "${home}/.local/share/junie"
fi

if [ -n "${USER_HOME:-}" ] && [ -e "${USER_HOME}/.local/bin/junie" ]; then
	/usr/bin/ln -sf "${USER_HOME}/.local/bin/junie" "${home}/.local/bin/junie"
fi

if [ -n "${GEMINI_HOME:-}" ] && [ -d "${GEMINI_HOME}" ]; then
	if [ -d "${home}/.gemini" ] && [ ! -L "${home}/.gemini" ]; then
		for token_file in antigravity-oauth-token-unified antigravity-oauth-token; do
			if [ -f "${home}/.gemini/antigravity-cli/${token_file}" ]; then
				mkdir -p "${GEMINI_HOME}/antigravity-cli"
				cp "${home}/.gemini/antigravity-cli/${token_file}" \
					"${GEMINI_HOME}/antigravity-cli/${token_file}"
			fi
		done
		rm -rf "${home}/.gemini"
	fi
	if [ -f "${GEMINI_HOME}/antigravity-cli/antigravity-oauth-token-unified" ] &&
		[ ! -e "${GEMINI_HOME}/antigravity-cli/antigravity-oauth-token-unified-session" ]; then
		: > "${GEMINI_HOME}/antigravity-cli/antigravity-oauth-token-unified-session"
	fi
	/usr/bin/ln -sfn "${GEMINI_HOME}" "${home}/.gemini"
fi

# Junie's instances do not follow JUNIE_HOME -- the CLI resolves them from
# user.home/.junie/instances -- so ~/.junie is a real directory the relay fills,
# and the read-only view is linked beside them rather than that directory moved.
if [ -n "${JUNIE_HOME:-}" ]; then
	mkdir -p "${home}/.junie"
	for name in AGENTS.md docs tools; do
		[ -e "${JUNIE_HOME}/${name}" ] && /usr/bin/ln -sfn "${JUNIE_HOME}/${name}" "${home}/.junie/"
	done
elif [ -n "${GEMINI_HOME:-}" ]; then
	mkdir -p "${home}/.junie"
	for name in AGENTS.md docs tools; do
		[ -e "${GEMINI_HOME}/${name}" ] && /usr/bin/ln -sfn "${GEMINI_HOME}/${name}" "${home}/.junie/"
	done
fi

# The host trees are mounted read-only at their own paths, so each of these is
# the host's own tool. ~/.local/bin leads PATH, which is what makes the host's
# uv, pnpm and node the ones that run. Each link is made only if the binary
# actually executes here: the host's build can be newer than this image's libc,
# and a link that cannot run would only shadow the tool the image ships.
link_bin() {
	[ -x "$1" ] || return 0
	"$1" --version > /dev/null 2>&1 || return 0
	/usr/bin/ln -sf "$1" "${home}/.local/bin/"
}

# node goes first: the node-hosted tools below are scripts whose shebang
# resolves node from PATH, so they cannot be tested until node is linked.
# fnm points its `default` alias at the active node version; fall back to
# whatever is installed when that alias is absent. pnpm keys its store layout to
# the pnpm that reads it, and that pnpm needs a node it can run on.
if [ "${AGENT_SBX_PNPM:-1}" = 1 ]; then
	for dir in "${USER_HOME}/.local/share/fnm/aliases/default/installation/bin" \
		"${USER_HOME}/.local/share/fnm/node-versions/"*/installation/bin; do
		if [ -x "${dir}/node" ]; then
			for bin in node npm npx corepack pnpx; do
				link_bin "${dir}/${bin}"
			done
			break
		fi
	done
fi

# Each tree is linked only when its switch left it on: the switches come from
# the project's `.sbx/config.toml`, and a tree left off is not mounted, so its
# host path is absent here and the test below would skip it anyway.
if [ -n "${USER_HOME:-}" ]; then
	link_bin "${USER_HOME}/.local/bin/agy"
fi
if [ "${AGENT_SBX_UV:-1}" = 1 ] && [ -n "${USER_HOME:-}" ]; then
	link_bin "${USER_HOME}/.local/bin/uv"
	link_bin "${USER_HOME}/.local/bin/uvx"
fi
if [ "${AGENT_SBX_PNPM:-1}" = 1 ]; then
	link_bin "${PNPM_HOME}/bin/pnpm"
fi

for brew_bin in /home/linuxbrew/.linuxbrew/bin "${USER_HOME:+${USER_HOME}/.linuxbrew/bin}"; do
	[ -d "${brew_bin}" ] || continue
	link_bin "${brew_bin}/overmind"
	if [ -x "${brew_bin}/tmux" ] && "${brew_bin}/tmux" -V > /dev/null 2>&1; then
		/usr/bin/ln -sf "${brew_bin}/tmux" "${home}/.local/bin/"
	fi
done

# pnpm reads store and cache locations from .npmrc. Writing them here rather
# than exporting them keeps one source of truth for the two, and .npmrc is
# where pnpm looks before it looks anywhere else.
#
# Each key is rewritten on every start, not added only when absent: a line an
# earlier sandbox wrote names an overlay this one may not have mounted, and
# pnpm would then keep its store and cache where nothing is.
NPMRC="${home}/.npmrc"
set_npmrc() {
	[ -f "${NPMRC}" ] || : > "${NPMRC}"
	NPMRC_KEY="$1" NPMRC_VALUE="$2" awk '
		index($0, ENVIRON["NPMRC_KEY"] "=") == 1 { next }
		{ print }
		END { print ENVIRON["NPMRC_KEY"] "=" ENVIRON["NPMRC_VALUE"] }
	' "${NPMRC}" > "${NPMRC}.new" && cat "${NPMRC}.new" > "${NPMRC}"
	rm -f "${NPMRC}.new"
}
if [ -n "${AGENT_PNPM_STORE:-}" ]; then
	set_npmrc store-dir "${AGENT_PNPM_STORE}"
fi
if [ -n "${AGENT_PNPM_CACHE:-}" ]; then
	set_npmrc cache-dir "${AGENT_PNPM_CACHE}"
fi
