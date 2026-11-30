#!/bin/bash
# Each CLI has a separate prefix so concurrent installs cannot replace each other's files.
set -eu
[[ $(id -u) != 0 ]] || { echo 'Latest AI tools must be installed by the guest user.' >&2; exit 1; }
case "$1" in
	codex) package=@openai/codex; policy=--ignore-scripts ;;
	claude) package=@anthropic-ai/claude-code; policy=--allow-scripts=@anthropic-ai/claude-code ;;
	*) exit 2 ;;
esac
npm install --global --prefix "$2" --registry=https://registry.npmjs.org \
	--include=optional "$policy" --no-audit --no-fund "$package@latest"
[[ -x "$2/bin/$1" ]] || { echo "npm did not install the $1 executable." >&2; exit 1; }
