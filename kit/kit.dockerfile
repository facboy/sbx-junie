# syntax=docker/dockerfile:1
# check=error=true
#
# A lint finding fails the build rather than being printed: `docker build --check` is
# not something a rebuild runs by itself, and an undefined variable or a stage named
# in caps is a mistake worth stopping for.
#
# Shared Playwright-enabled workload base image for host-mounted coding agents.
#
# The sandbox boots this instead of a bare template because a template carries
# almost none of the libraries a Playwright browser links: without them `chrome`
# exits with "error while loading shared libraries: libglib-2.0.so.0". The
# browsers themselves stay where they are -- the host's Playwright cache, mounted
# in -- so nothing here installs a browser, only what a browser needs to run.
ARG BASE_IMAGE=docker/sandbox-templates:shell-docker
FROM ${BASE_IMAGE}

# Re-declared inside the stage: an ARG defined before the first FROM is a global
# build arg, visible only to FROM lines. Without this, the LABEL below would
# expand to an empty string.
ARG BASE_IMAGE
ARG BASE_IMAGE_DIGEST=""

# The Playwright release whose dependency set this image installs. The set
# tracks that release, so this belongs beside the spec's pinned Playwright: when
# WebKit's bundle starts linking a library that is not here, the browser fails on
# a missing soname and this is what has to move. It also decides which distro the
# host's bundle is built for -- the host cache has to be repopulated with the
# release this pins.
ARG PLAYWRIGHT_VERSION=1.66.1

USER root

# Playwright is installed only to run its own dependency resolver, which knows the
# package names for each distro and so is not a list to keep by hand here. It
# covers the libraries the browsers link and the DRI drivers headless WebKit loads
# by path for EGL. `install-deps` fetches no browser, which is the point: the
# browsers come from the mount, and `--with-deps` would download them too. It shells
# out to `apt-get install` with no frontend of its own and there is no tty here, so
# the export has to cover it. Playwright and the indexes are removed in the same
# layer, leaving what it pulled and nothing else.
#
# `fonts-dejavu-core` is named rather than left to that resolver, which brings fonts
# of its own choosing: `monospace` has to resolve to a font carrying the box-drawing
# and block glyphs a terminal UI draws, and DejaVu is the usual fallback.
RUN export DEBIAN_FRONTEND=noninteractive \
 && apt-get update \
 && npm install -g "playwright@${PLAYWRIGHT_VERSION}" \
 && npx playwright install-deps chromium firefox webkit \
 && apt-get install -y --no-install-recommends \
      docker-ce-rootless-extras \
      fonts-dejavu-core \
      fuse-overlayfs \
      iproute2 \
      python3-yaml \
      shellcheck \
      slirp4netns \
      uidmap \
 && npm uninstall -g playwright \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/*

# Static GitHub Actions workflow linter, placed after Playwright deps so version
# bumps do not invalidate the browser-library layer, and before apt upgrades so
# daily upgrades reuse this layer.
ARG TARGETARCH
ARG ACTIONLINT_VERSION=1.7.12
RUN curl -fsSL -o /tmp/actionlint.tar.gz \
     "https://github.com/rhysd/actionlint/releases/download/v${ACTIONLINT_VERSION}/actionlint_${ACTIONLINT_VERSION}_linux_${TARGETARCH}.tar.gz" \
 && curl -fsSL -o /tmp/actionlint_checksums.txt \
     "https://github.com/rhysd/actionlint/releases/download/v${ACTIONLINT_VERSION}/actionlint_${ACTIONLINT_VERSION}_checksums.txt" \
 && grep -E "[[:space:]]actionlint_${ACTIONLINT_VERSION}_linux_${TARGETARCH}\.tar\.gz\$" /tmp/actionlint_checksums.txt \
     | sed "s|actionlint_${ACTIONLINT_VERSION}_linux_${TARGETARCH}.tar.gz|/tmp/actionlint.tar.gz|" \
     | sha256sum -c - \
 && tar -xzf /tmp/actionlint.tar.gz -C /usr/local/bin actionlint \
 && chmod 0755 /usr/local/bin/actionlint \
 && rm -f /tmp/actionlint.tar.gz /tmp/actionlint_checksums.txt

# Separate layer so daily apt upgrades produce a small delta instead of
# invalidating the Playwright dependency layer above.
ARG APT_UPGRADE_STAMP=""
RUN : "${APT_UPGRADE_STAMP}" \
 && export DEBIAN_FRONTEND=noninteractive \
 && apt-get update \
 && apt-get upgrade -y --no-install-recommends -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" \
 && rm -rf /var/lib/apt/lists/*

# Strip VM-root grants (`sudo` and rootful `docker` group) so nested `:ro`
# workspace mounts hold inside the sandbox; Testcontainers uses rootless Docker.
RUN rm -f /etc/sudoers.d/agent \
 && gpasswd -d agent sudo || true \
 && gpasswd -d agent docker || true

# Docker 29's containerd overlayfs snapshotter fails with EINVAL on nested overlayfs.
RUN cat <<'EOF' > /usr/local/bin/start-rootless-docker && chmod 0755 /usr/local/bin/start-rootless-docker
#!/bin/sh
export HOME="${HOME:-/home/agent}"
export PATH="${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
runtime_dir="${SBX_DOCKER_RUNTIME_DIR:-/tmp/agent-runtime}"
export XDG_RUNTIME_DIR="${runtime_dir}"
mkdir -p "${runtime_dir}" && chmod 0700 "${runtime_dir}"
config_dir="${XDG_CONFIG_HOME:-${HOME}/.config}/docker"
daemon_json="${config_dir}/daemon.json"
if [ ! -f "${daemon_json}" ]; then
	if [ -r /dev/fuse ] && [ -w /dev/fuse ] && command -v fuse-overlayfs >/dev/null 2>&1; then
		storage_driver="fuse-overlayfs"
	else
		storage_driver="vfs"
	fi
	mkdir -p "${config_dir}"
	printf '{\n  "features": {\n    "containerd-snapshotter": false\n  },\n  "storage-driver": "%s"\n}\n' "${storage_driver}" > "${daemon_json}"
fi
command -v dockerd-rootless.sh >/dev/null 2>&1 || exit 0
if command -v flock >/dev/null 2>&1; then
	exec 9>"${runtime_dir}/start.lock"
	flock -n 9 || exit 0
fi
if [ -S "${runtime_dir}/docker.sock" ] && command -v docker >/dev/null 2>&1 \
	&& DOCKER_HOST="unix://${runtime_dir}/docker.sock" docker info >/dev/null 2>&1; then
	exit 0
fi
rm -rf \
	"${runtime_dir}/docker.sock" \
	"${runtime_dir}/docker.pid" \
	"${runtime_dir}/dockerd-rootless" \
	"${runtime_dir}/docker" \
	"${runtime_dir}/runc"
setsid -f dockerd-rootless.sh </dev/null >"${runtime_dir}/dockerd.log" 2>&1
EOF

# Dispatcher entrypoint for host-mounted agent mixins: selects SBX_AGENT if set,
# otherwise falls back to whichever host CLI agent-init.sh linked, or a login bash.
RUN cat <<'EOF' > /usr/local/bin/sbx-entrypoint && chmod 0755 /usr/local/bin/sbx-entrypoint
#!/bin/sh
umask 022
/usr/local/bin/start-rootless-docker
if [ -n "${SBX_AGENT:-}" ]; then
	agent="${SBX_AGENT}"
elif [ -x /home/agent/.local/bin/junie ]; then
	agent=junie
elif [ -x /home/agent/.local/bin/agy ]; then
	agent=agy
else
	exec /bin/bash -l "$@"
fi
case "${agent}" in
	antigravity | agy) exec agy --dangerously-skip-permissions "$@" ;;
	sh | bash) exec "${agent}" -l "$@" ;;
	*) exec "${agent}" "$@" ;;
esac
EOF

RUN printf 'umask 022\n' > /etc/profile.d/00-umask.sh && chmod 0644 /etc/profile.d/00-umask.sh

# The image ships only C, C.utf8 and POSIX, so a host's en_US.UTF-8 name
# resolves back to ASCII here and only C.UTF-8 is any use. Unset, the JVM
# takes ANSI_X3.4-1968 for the console and writes a ? for every non-ASCII
# character, which is the TUI's borders and any accented text.
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PATH="/home/agent/.local/bin:${PATH}" \
    DOCKER_HOST="unix:///tmp/agent-runtime/docker.sock"

# Back to the base's own user: `USER root` above would otherwise be the last word,
# and the spec's entrypoint runs as whoever this names.
USER agent

# Overrides the base's inherited flavor -- left alone it would report
# "shell-docker" rather than this kit.
LABEL com.docker.sandboxes.flavor="agent-sbx"
# Disables the inherited rootful dockerd startup from shell-docker; Testcontainers uses rootless Docker.
LABEL com.docker.sandboxes.start-docker="false"

# Nothing in sbx reads this; records what the floating base resolved to at build
# time, which is the one place the produced image says what it was built on.
LABEL com.docker.sandboxes.base="${BASE_IMAGE}"
LABEL org.opencontainers.image.source="https://github.com/facboy/sbx-junie"
LABEL org.opencontainers.image.base.name="${BASE_IMAGE}"
LABEL org.opencontainers.image.base.digest="${BASE_IMAGE_DIGEST}"

ENTRYPOINT ["/usr/local/bin/sbx-entrypoint"]
