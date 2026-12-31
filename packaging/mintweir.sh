#!/bin/sh
# The packaged command. "-I" keeps the caller's Python settings, packages and working
# directory out of the proxy. Which setup it works on is decided in shared/paths.py.
exec /usr/lib/mintweir/bin/python3 -I -m mintweir.cli "$@"
