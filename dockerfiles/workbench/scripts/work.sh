#!/bin/bash
set -eu

if [[ $# != 1 ]]; then echo 'usage: work <target>' >&2; exit 2; fi
checkout=${PATH_DOCKERFILES:-"${HOME}/git/github.com/hinoshiba/dockerfiles"}
make -C "$checkout" "target=$1"
make -C "$checkout" stop "target=$1" || :
