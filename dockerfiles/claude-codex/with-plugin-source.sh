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
marketplace=""
git_config_count=2
if [[ ${1:-} == --install-standard ]]; then
    plugin=$2 marketplace=$3 repository=$4
    case "$name:$plugin@$marketplace" in
        openai:codex@openai-codex|official:security-guidance@claude-plugins-official) ;;
        *) exit 1 ;;
    esac
    [[ ${CLAUDE_CODE_PLUGIN_PREFER_HTTPS-1} == 1 ]] || exit 1
    [[ "$upstream" == "https://github.com/$repository.git" ]] || exit 1
    set -- plugin install "$plugin" --marketplace "$repository" --scope user
fi
without_seed() {
    # A live catalog could declare a different name. The caller retries with
    # the explicit plugin@marketplace command whenever this seed cannot be used.
    [[ -z $marketplace ]] || exit 1
    exec claude "$@"
}
if [[ ${DOCKERFILES_AI_PLUGIN_SEEDS:-} != 1 || ! -d $seed || -n ${GIT_CONFIG_COUNT:-} || -e "$HOME/.netrc" || -e "$HOME/.git-credentials" ]]; then
    without_seed "$@"
fi
for key in ${!GIT_@}; do
    case "$key" in GIT_TERMINAL_PROMPT|GIT_CONFIG_NOSYSTEM) ;; *) without_seed "$@" ;; esac
done
for key in http_proxy https_proxy all_proxy no_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY \
        SSL_CERT_FILE SSL_CERT_DIR CURL_CA_BUNDLE SSH_ASKPASS; do
    [[ -z ${!key:-} ]] || without_seed "$@"
done
# Respect configured credentials, URL rewrites, transport restrictions and proxies.
git config --name-only --get-regexp '^(http\.|https\.|credential\.|url\.|protocol\.|core\.(gitproxy|sshcommand|askpass)$|remote\..*\.proxy|include(if)?\.)' >/dev/null 2>&1
[[ $? == 1 ]] || without_seed "$@"
git_seed=(git -c safe.directory="$seed" --git-dir="$seed")
origin=$("${git_seed[@]}" config --get remote.origin.url) || without_seed "$@"
[[ $origin == "$upstream" ]] || without_seed "$@"
if [[ -n $marketplace ]]; then
    catalog=HEAD:.claude-plugin/marketplace.json
    set -o pipefail
    "${git_seed[@]}" cat-file blob "$catalog" | python3 -ISc '
import json
import sys

marketplace, plugin = sys.argv[1:]
limit = 2 * 1024 * 1024
raw = sys.stdin.buffer.read(limit + 1)
if len(raw) > limit:
    sys.exit(1)
try:
    catalog = json.loads(raw)
    if catalog["name"] != marketplace or not isinstance(catalog["plugins"], list):
        sys.exit(1)
    sources = [entry["source"] for entry in catalog["plugins"] if entry["name"] == plugin]
except (KeyError, TypeError, ValueError, RecursionError):
    sys.exit(1)
sys.exit(0 if sources == ["./plugins/" + plugin] else 1)
' "$marketplace" "$plugin" || exit 1
    # Claude filters GIT_ALLOW_PROTOCOL from its git subprocesses. Git config
    # enforces the local transport, and the HTTPS preference skips Claude's SSH probe.
    git_config_count=4
    export GIT_CONFIG_KEY_2=protocol.allow GIT_CONFIG_VALUE_2=never
    export GIT_CONFIG_KEY_3=protocol.file.allow GIT_CONFIG_VALUE_3=always
    export GIT_ALLOW_PROTOCOL=file CLAUDE_CODE_PLUGIN_PREFER_HTTPS=1
fi
if [[ $name == ecc ]]; then
    pinned=$("${git_seed[@]}" rev-parse --verify 'HEAD^{commit}') || without_seed "$@"
    [[ $pinned == c05b2d6614f62f6db0047669aa4eefb223d478f9 ]] || without_seed "$@"
fi
if env GIT_CONFIG_COUNT="$git_config_count" GIT_CONFIG_KEY_0="url.file://$seed.insteadOf" GIT_CONFIG_VALUE_0="$upstream" \
        GIT_CONFIG_KEY_1=safe.directory GIT_CONFIG_VALUE_1="$seed" claude "$@"; then
    if [[ -n $marketplace ]]; then
        printf '[skills] Installed %s@%s with its verified marketplace in user scope.\n' "$plugin" "$marketplace"
    fi
    exit 0
fi
# A transport/version mismatch must leave normal plugin installation available.
without_seed "$@"
