#!/bin/sh
# The acceptance tests are run by the test runner; this only calls it.
exec python3 "$(dirname "$0")/run.py" "$@"
