#!/usr/bin/env bash
# The whole suite on every Python 3 found on this machine (python3.8 to python3.14 on the PATH), not only the one
# the Docker image uses. The project has no hosted CI: run this before each merge, and after upgrading Python on
# the machine that runs the daily jobs.
#   tests/all_pythons.sh            # every python3.X found
#   tests/all_pythons.sh 3.12 3.14  # just these
set -u
cd "$(dirname "$0")/.."
versions=("$@")
[ ${#versions[@]} -eq 0 ] && versions=(3.8 3.9 3.10 3.11 3.12 3.13 3.14)
ran=0; failed=()
for v in "${versions[@]}"; do
  py=$(command -v "python$v" || true)
  [ -n "$py" ] || continue
  ran=$((ran + 1))
  echo "== python$v ($py)"
  if "$py" -m unittest discover -s tests -q; then echo "== python$v: OK"; else failed+=("$v"); fi
done
if [ "$ran" -eq 0 ]; then echo "no python3.X found for: ${versions[*]}"; exit 2; fi
if [ ${#failed[@]} -gt 0 ]; then echo "FAILED on python ${failed[*]}"; exit 1; fi
echo "all $ran Pythons passed"
