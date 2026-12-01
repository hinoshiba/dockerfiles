#!/bin/bash
# Keep Claude's real marketplace IDs, installation records and upstream origins.
# The URL rewrite applies only to this one native CLI command.
set -u
name=$1
shift
case "$name" in
    openai) upstream=https://github.com/openai/codex-plugin-cc.git ;;
    official) upstream=https://github.com/anthropics/claude-plugins-official.git ;;
    ecc) upstream=https://github.com/affaan-m/ECC.git ;;
    *) exit 2 ;;
esac
seed=/run/dockerfiles-ai-plugins/"$name".git
if [[ ${DOCKERFILES_AI_PLUGIN_SEEDS:-} != 1 || ! -d $seed || -n ${GIT_CONFIG_COUNT:-} || -e "$HOME/.netrc" || -e "$HOME/.git-credentials" ]]; then
    exec claude "$@"
fi
for key in ${!GIT_@}; do
    case "$key" in GIT_TERMINAL_PROMPT|GIT_CONFIG_NOSYSTEM) ;; *) exec claude "$@" ;; esac
done
for key in http_proxy https_proxy all_proxy no_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY \
        SSL_CERT_FILE SSL_CERT_DIR CURL_CA_BUNDLE SSH_ASKPASS; do
    [[ -z ${!key:-} ]] || exec claude "$@"
done
# Respect configured credentials, URL rewrites, transport restrictions and proxies.
git config --name-only --get-regexp '^(http\.|https\.|credential\.|url\.|protocol\.|core\.(gitproxy|sshcommand|askpass)$|remote\..*\.proxy|include(if)?\.)' >/dev/null 2>&1
[[ $? == 1 ]] || exec claude "$@"
origin=$(git -c safe.directory="$seed" --git-dir="$seed" config --get remote.origin.url) || exec claude "$@"
[[ $origin == "$upstream" ]] || exec claude "$@"
if [[ $name == ecc ]]; then
    pinned=$(git -c safe.directory="$seed" --git-dir="$seed" rev-parse --verify 'HEAD^{commit}') || exec claude "$@"
    [[ $pinned == c05b2d6614f62f6db0047669aa4eefb223d478f9 ]] || exec claude "$@"
fi
if env GIT_CONFIG_COUNT=2 GIT_CONFIG_KEY_0="url.file://$seed.insteadOf" GIT_CONFIG_VALUE_0="$upstream" \
        GIT_CONFIG_KEY_1=safe.directory GIT_CONFIG_VALUE_1="$seed" claude "$@"; then
    exit 0
fi
# A transport/version mismatch must leave normal plugin installation available.
exec claude "$@"
