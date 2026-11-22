#!/bin/bash

set -eu

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
KIT="${SCRIPT_DIR}/kit"

# The image the spec names, so a plain run rebuilds what the sandbox boots.
# `IMAGE` names another tag, and any argument is passed to `docker buildx build`.
IMAGE="${IMAGE:-docker.io/facboy/agent-sbx:latest}"

docker buildx build --pull -f "${KIT}/kit.yaml" --tag "${IMAGE}" "$@" "${KIT}"

echo "built ${IMAGE}"
