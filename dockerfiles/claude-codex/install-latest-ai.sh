#!/bin/bash
# Each CLI has a separate prefix so concurrent installs cannot replace each other's files.
set -eu
[[ $(id -u) != 0 ]] || { echo 'Latest AI tools must be installed by the guest user.' >&2; exit 1; }
case "$1" in
	codex) package=@openai/codex; policy=--ignore-scripts ;;
	claude) package=@anthropic-ai/claude-code; policy=--allow-scripts=@anthropic-ai/claude-code ;;
	*) exit 2 ;;
esac
# Import only opaque bytes. npm independently resolves @latest and accepts a
# cached body only when its digest matches the selected registry manifest.
seed="/run/dockerfiles-ai-packages/$1.tgz"
if [[ ${DOCKERFILES_AI_PACKAGE_SEEDS:-} == 1 ]]; then
	if [[ ${DOCKERFILES_AI_DIRECT_SEEDS:-} == 1 && ( ( -f $seed && -f /run/dockerfiles-ai-packages/$1-wrapper.tgz ) || -d /run/dockerfiles-ai-packages/$1-resume ) ]]; then
		resolver_options=single-request-reopen
		if [[ ${DOCKERFILES_AI_DEFAULT_RESOLVER:-} == 1 ]]; then
			# Retry a lost first query promptly on the prepared guest's local DNS gateway.
			resolver_options+=' timeout:1 attempts:5'
		fi
		if RES_OPTIONS="${RES_OPTIONS-$resolver_options}" python3 -I /usr/local/libexec/install-current-ai.py "$1" "$2"; then
			exit 0
		fi
	fi
fi
if [[ ${DOCKERFILES_AI_PACKAGE_SEEDS:-} == 1 && -f $seed ]]; then
	if cache=$(npm config get cache) && node /usr/local/libexec/seed-npm-package.cjs "$(command -v npm)" "$cache" "$seed" "$1"; then
		echo "[ai] Imported the $1 package seed into the guest npm cache."
	else
		echo "[ai] Package seed unavailable for $1; continuing with npm." >&2
	fi
fi
npm install --global --prefix "$2" --registry=https://registry.npmjs.org \
	--include=optional "$policy" --no-audit --no-fund "$package@latest"
[[ -x "$2/bin/$1" ]] || { echo "npm did not install the $1 executable." >&2; exit 1; }
