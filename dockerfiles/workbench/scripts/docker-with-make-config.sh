#!/bin/bash
set -euo pipefail

credentials="${HOME}/.docker.credential.gpg"
config_dir="${HOME}/.docker"
config="${config_dir}/config.json"

if [ -e "$config" ] || [ ! -f "$credentials" ] || [ "${DOCKER_CONFIG:-$config_dir}" != "$config_dir" ]; then
    exec "${DOCKERFILES_REAL_DOCKER:-/usr/bin/docker}" "$@"
fi

# A failed decryption or a competing shell must never expose partial registry credentials.
(
    umask 077
    mkdir -p "$config_dir"
    pending=$(mktemp "${config_dir}/.config.XXXXXXXX")
    trap 'rm -f "$pending"' EXIT
    encoded=$(gpg --decrypt "$credentials" | base64 | tr -d '\n')
    if [ -z "$encoded" ]; then
        echo 'Docker registry credentials are empty.' >&2
        exit 1
    fi
    printf '{"auths":{"https://index.docker.io/v1/":{"auth":"%s"}}}\n' "$encoded" > "$pending"
    ln "$pending" "$config" 2>/dev/null || [ -f "$config" ]
)
exec "${DOCKERFILES_REAL_DOCKER:-/usr/bin/docker}" "$@"
