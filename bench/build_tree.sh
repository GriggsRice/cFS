#!/bin/bash
# Runs inside the container: copy the read-only source to the work volume and build cFS with unit tests enabled.
set -o pipefail
cd /work
[ -d cFS ] || cp -a /src cFS
cd cFS
goals="prep install"
[ "$1" = "--check" ] && goals="prep install runtest"
for goal in $goals; do
  start=$(date +%s)
  if [ $goal = prep ]; then make native_std.$goal > /work/$goal.log 2>&1; else make native_std.$goal -j"$(nproc)" > /work/$goal.log 2>&1; fi
  rc=$?
  echo "== $goal rc=$rc $(( $(date +%s) - start ))s"; tail -n 12 /work/$goal.log | cut -c1-200
  [ $rc = 0 ] || exit $rc
done
