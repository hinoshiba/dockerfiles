#!/bin/sh
# Run inside a disposable workbench container with its bundled Vim plugins.
set -eu
test_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
export HOME="$fixture/home" SCREENDIR="$fixture/screen" VIM_GRID_SCRIPT="$test_dir/screen-vim-grid.vim"
export LANG=ja_JP.UTF-8 LC_ALL=ja_JP.UTF-8
mkdir -m 700 "$HOME" "$SCREENDIR"
mkdir -p "$HOME/.shared_cache/vim" "$HOME/tree/aaa-親-dir"
ln -s /var/dotfiles/.vim "$HOME/.vim"
# A single window makes each Vim row addressable below the Screen caption.
touch "$HOME/.screen_layout" "$HOME/tree/aaa-親-dir/子ども.txt" "$HOME/tree/漢字·Δ.txt"
touch "$HOME/tree/長い名前-123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ.txt"
awk 'BEGIN {for (i=1; i<=70; i++) printf "row%02d 日本語 | body %02d\n", i, i}' > "$HOME/tree/editor.txt"
cd "$HOME"
rc=0
vim -Nu NONE -N -n -i NONE -es -S "$VIM_GRID_SCRIPT" || rc=$?
cat "$HOME/report"
exit "$rc"
