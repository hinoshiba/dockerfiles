#!/bin/bash
set -eu

if [[ $# != 1 ]]; then echo 'usage: template <go|node|python|rust>' >&2; exit 2; fi
target=$1
case "$target" in
    go) image=golang ;;
    node|python|rust) image=$target ;;
    *) echo "Unknown template: $target" >&2; exit 2 ;;
esac
templates=${DOCKERFILES_TEMPLATES:-/usr/local/src/templates}
version=$(cat "$templates/$target/version")
[[ $version =~ ^[0-9]+(\.[0-9]+)*$ ]] || { echo 'Invalid template image version' >&2; exit 1; }
temporary=$(mktemp ./.template-makefile.XXXXXXXX)
trap 'rm -f "$temporary"' EXIT
{
    printf 'TEMPLATE_LANGUAGE := %s\nTARGET ?= %s\nVERSION ?= %s\n\n' "$target" "$image" "$version"
    cat "$templates/common.mk"
    if [[ $target == go || $target == python ]]; then
        printf '\n'
        cat "$templates/$target/Makefile"
    fi
} > "$temporary"
if [[ -d Makefile ]]; then echo "Makefile is a directory" >&2; exit 1; fi
if [[ -e Makefile || -L Makefile ]]; then
    printf 'Replace existing Makefile? [y/N] ' >&2
    read -r answer || exit 1
    [[ $answer == y || $answer == Y ]] || exit 1
    # Replace the directory entry atomically and preserve the existing mode.
    chmod "$(stat -c %a Makefile 2>/dev/null || stat -f %Lp Makefile)" "$temporary"
else
    chmod 644 "$temporary"
fi
mv -f "$temporary" Makefile
case "$target" in
    python) ignores=('__pycache__/**') ;;
    go) ignores=('bin/' 'vendor/' 'go.sum') ;;
    *) exit 0 ;;
esac
for pattern in "${ignores[@]}"; do
    if ! grep -qxF "$pattern" .gitignore 2>/dev/null; then printf '%s\n' "$pattern" >> .gitignore; fi
done
