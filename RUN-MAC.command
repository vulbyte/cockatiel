#!/bin/bash
# RUN-MAC.command — double-click this in Finder to build + launch Cockatiel.
# It is a thin wrapper around the shared unix launcher next to it.
# Extra args are forwarded; e.g. `bash RUN-MAC.command --dev` runs dev mode
# (configs reset to defaults each run).
DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$DIR/RUN-UNIX.sh" "$@"
