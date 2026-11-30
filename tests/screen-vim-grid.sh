#!/bin/sh
# Run inside a disposable workbench container with its bundled Vim plugins.
set -eu
test_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
export HOME="$fixture/home" SCREENDIR="$fixture/screen" VIM_GRID_SCRIPT="$test_dir/screen-vim-grid.vim"
export LANG=ja_JP.UTF-8 LC_ALL=ja_JP.UTF-8
export VIM_GRID_BIN="$fixture/bin" VIM_GRID_REAL_VIM="$(command -v vim)"
mkdir -m 700 "$HOME" "$SCREENDIR" "$VIM_GRID_BIN"
# The default layout starts "vim" in window zero. Drive that real instance
# without changing the layout or launching an extra window in its place.
cat > "$VIM_GRID_BIN/vim" <<'VIM'
#!/bin/sh
exec "$VIM_GRID_REAL_VIM" -Nu "${VIM_GRID_VIMRC:-/etc/dotfiles/vimrc}" -N -n -i NONE "$HOME/tree/editor.txt" -S "$VIM_GRID_SCRIPT"
VIM
chmod 700 "$VIM_GRID_BIN/vim"
mkdir -p "$HOME/.shared_cache/vim" "$HOME/tree/aaa-親-dir"
ln -s /var/dotfiles/.vim "$HOME/.vim"
touch "$HOME/tree/aaa-親-dir/子ども.txt" "$HOME/tree/漢字·Δ.txt"
touch "$HOME/tree/長い名前-123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ.txt"
awk 'BEGIN {for (i=1; i<=70; i++) printf "row%02d 日本語 | body %02d\n", i, i}' > "$HOME/tree/editor.txt"
cd "$HOME"
rc=0
vim -Nu NONE -N -n -i NONE -es -S "$VIM_GRID_SCRIPT" || rc=$?
cat "$HOME/report"
exit "$rc"
