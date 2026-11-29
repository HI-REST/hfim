#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
#
# scripts/publish-sim-image.sh [--dry-run] <package-checkout> <version>
#
# For maintainers: publish the Docker image of a simulator package that was
# built on this machine, so `hfim sim install` and `hfim setup` download it
# instead of building it. Nothing calls this script; a maintainer runs it by
# hand, once per release, and it builds nothing.
#
# Before:
#   1. In the package checkout, at the commit of the release, build the image:
#      ./build.sh   (it tags hfim-sim-<name>:<version>)
#   2. docker login ghcr.io, with a token that may write packages of the
#      organization (HFIM_IMAGE_REGISTRY names another registry).
#
# What it does:
#   1. Checks that <package-checkout>/manifest.yaml is the manifest of
#      <version> and that Docker holds its image (runtime.docker.image).
#   2. Tags that image as $HFIM_IMAGE_REGISTRY/hfim-sim-<name>:<version>
#      (default registry ghcr.io/hi-rest) and pushes it.
#   3. Prints the digest the registry stored, the image's platform, and the
#      runtime.docker.prebuilt lines to add to the manifest.
#
# After:
#   1. Add the printed lines under runtime.docker in manifest.yaml, commit,
#      and tag the release v<version> on that commit. An install reads the
#      key from the tag, so a release tagged before the lines were added
#      keeps building its image.
#   2. On a new registry package, make it public (GitHub: the package's
#      settings, "Change visibility"), or every pull fails without a login
#      and each install falls back to the build.
#   3. Check it on a clean machine: `hfim sim install <name>@<version>`
#      prints "downloading prebuilt image ... done".
#
# --dry-run prints the docker commands and runs none of them.
set -euo pipefail

dry=0
if [ "${1:-}" = "--dry-run" ]; then dry=1; shift; fi
if [ "$#" -ne 2 ]; then
    echo "usage: scripts/publish-sim-image.sh [--dry-run] <package-checkout> <version>" >&2
    exit 2
fi
checkout="$1"
version="$2"
manifest="$checkout/manifest.yaml"
registry="${HFIM_IMAGE_REGISTRY:-ghcr.io/hi-rest}"

if [ ! -f "$manifest" ]; then
    echo "$checkout has no manifest.yaml: give the checkout of a simulator package." >&2
    exit 1
fi

# name, version and the image of the manifest, read as build.sh reads them
field() { grep -E "^$1:" "$manifest" | head -n1 | awk '{print $2}'; }
name=$(field name)
declared=$(field version)
local_image=$(grep -E '^[[:space:]]+image:' "$manifest" | head -n1 | awk '{print $2}')

if [ "$declared" != "$version" ]; then
    echo "$manifest is version ${declared:-(none)}, not $version." >&2
    exit 1
fi
if [ -z "$local_image" ]; then
    echo "$name@$version has no runtime.docker.image: it has no Docker form to publish." >&2
    exit 1
fi
remote="$registry/$name:$version"

run() {
    if [ "$dry" = 1 ]; then
        echo "would run: $*"
    else
        "$@"
    fi
}

if [ "$dry" = 0 ] && ! docker image inspect "$local_image" >/dev/null 2>&1; then
    echo "Docker holds no image $local_image. Build it first: (cd $checkout && ./build.sh)" >&2
    exit 1
fi

run docker tag "$local_image" "$remote"
run docker push "$remote"
if [ "$dry" = 1 ]; then
    echo "would print the digest of $remote and the manifest lines to add"
    exit 0
fi

ref=$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$remote" \
      | grep -F "$registry/$name@sha256:" | head -n1)
if [ -z "$ref" ]; then
    echo "Docker reports no registry digest for $remote after the push." >&2
    exit 1
fi
platform=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$local_image")

echo
echo "published $remote"
echo "digest    ${ref#*@}"
echo "platform  $platform"
echo
echo "Add under runtime.docker in $manifest:"
echo
echo "    prebuilt:"
echo "      ref: $ref"
echo "      platforms: [$platform]"
echo
echo "platforms names the hosts that download the image; any other host builds"
echo "it. A package whose image is $platform on every host (an arm64 Mac runs it"
echo "emulated, as it runs the image a build there makes) lists the arm64 hosts"
echo "too: platforms: [linux/amd64, linux/arm64]."
