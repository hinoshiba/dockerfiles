#!/bin/bash
set -eu

if [[ $# != 1 ]]; then echo 'usage: work-git <target>' >&2; exit 2; fi
checkout=${PATH_DOCKERFILES:-"${HOME}/git/github.com/hinoshiba/dockerfiles"}
git_root=$HOME/git
options=("mount=$git_root")
case "$PWD" in
    "$git_root"|"$git_root"/*) options+=("work_dir=$PWD") ;;
esac
make -C "$checkout" "target=$1" "${options[@]}"
make -C "$checkout" stop "target=$1" || :
