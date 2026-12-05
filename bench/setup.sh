#!/bin/bash
# One-time setup: fetch the submodules, build the image, copy the tree into a Docker volume and build cFS
# with unit tests enabled. Pass --check to also run NASA's whole unit-test suite once (slow).
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE=${CFS_IMAGE:-cfs-bench:1}
VOLUME=${CFS_WORK_VOLUME:-cfs-work}
[ -f cfe/CMakeLists.txt ] || git submodule update --init --recursive
docker build -t "$IMAGE" --build-arg UID="$(id -u)" --build-arg GID="$(id -g)" bench
docker volume create "$VOLUME" >/dev/null
docker run --rm -v "$PWD":/src:ro -v "$VOLUME":/work "$IMAGE" bash /src/bench/build_tree.sh "$@"
echo "Ready. Next: python3 bench/make_blank.py <dir> to get a tree without the tests, then python3 bench/evaluate.py <tag> <dir>."
