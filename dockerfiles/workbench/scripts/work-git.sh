#!/bin/bash
set -eu

if [[ $# != 1 ]]; then echo 'usage: work-git <target>' >&2; exit 2; fi
checkout=${PATH_DOCKERFILES:-"${HOME}/git/github.com/hinoshiba/dockerfiles"}
git_root=$(cd -- "$HOME/git" && pwd -P)
project=$(pwd -P)
options=("mount=$git_root")
case "$project" in
    "$git_root"|"$git_root"/*) options+=("work_dir=$project") ;;
esac
make -C "$checkout" "target=$1" "${options[@]}"
make -C "$checkout" stop "target=$1" || :
