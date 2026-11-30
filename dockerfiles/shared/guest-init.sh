# Sourced by both root entrypoints before starting the requested guest command.
create_guest_user() {
    local uid=${LOCAL_UID:-9001} gid=${LOCAL_GID:-9001}
    printf 'Starting with UID: %s, GID: %s\n' "$uid" "$gid"
    getent group docker >/dev/null || groupadd docker
    if [ -n "${LOCAL_DOCKER_GID:-}" ]; then groupmod -g "$LOCAL_DOCKER_GID" docker; fi
    useradd -u "$uid" -o -m "$LOCAL_WHOAMI"
    groupmod -g "$gid" "$LOCAL_WHOAMI"
    usermod -L -aG docker "$LOCAL_WHOAMI"
    printf '%s ALL=NOPASSWD: ALL\n' "$LOCAL_WHOAMI" > /etc/sudoers.d/container-user
    chmod 440 /etc/sudoers.d/container-user
}

stage_apple_ssh_files() {
    local directory=$1
    [ -n "${DOCKERFILES_APPLE_SSH_LINKS:-}" ] || return 0
    # Apple projects SSH entries individually. Reconstruct links only in the
    # guest image, keeping any socket already forwarded at the same name.
    if [ -L "$directory" ] || { [ -d "$directory" ] && [ "$(findmnt -n -o TARGET -T "$directory")" != / ]; }; then
        echo 'ERROR: SSH entry mounts need a guest-local directory.' >&2
        return 1
    fi
    install -d -o root -g "${LOCAL_GID:-9001}" -m 750 "$directory"
    [ "$DOCKERFILES_APPLE_SSH_LINKS" != '{}' ] || return 0
    python3 - "$directory" <<'PYLINK'
import json, os, sys
from pathlib import Path

for name, target in json.loads(os.environ['DOCKERFILES_APPLE_SSH_LINKS']).items():
    if Path(name).name != name or name in ('', '.', '..'):
        raise ValueError('Invalid SSH link name')
    try:
        os.symlink(target, Path(sys.argv[1]) / name)
    except FileExistsError:
        pass
PYLINK
}

grant_socket_group() {
    local socket=$1 mode group
    sudo -u "$LOCAL_WHOAMI" test -w "$socket" && return 0
    # A Docker bind mount is the daemon's inode. Grant the user its existing
    # group permission without changing the owner or mode on the host.
    mode=$(stat -c '%a' "$socket")
    if (( 8#$mode & 0020 )); then
        group=$(stat -c '%g' "$socket")
        getent group "$group" >/dev/null || groupadd -g "$group" "socket-$group"
        usermod -aG "$group" "$LOCAL_WHOAMI"
    fi
    if ! sudo -u "$LOCAL_WHOAMI" test -w "$socket"; then
        echo "ERROR: Guest user cannot access $socket with its existing permissions." >&2
        return 1
    fi
}

stage_guest_sockets() {
    local home=$1 ssh_directory=$2 docker_required=$3 socket parent
    if [ "${DOCKERFILES_ENGINE:-}" = apple ] && [ -S /var/run/docker.sock ]; then
        chown root:docker /var/run/docker.sock
        chmod 660 /var/run/docker.sock
    elif [ "$docker_required" = required ] && [ "${DOCKER_SOCKET_DISABLED:-}" != 1 ] && [ ! -S /var/run/docker.sock ]; then
        echo 'ERROR: Docker socket is missing; set docker_socket=n to disable Docker integration.' >&2
        return 1
    fi
    for socket in /var/run/docker.sock "${SSH_AUTH_SOCK:-}" "${SSH_AGENT_ALIAS:-}"; do
        [ -S "$socket" ] || continue
        if [ "${DOCKERFILES_ENGINE:-}" != apple ]; then
            grant_socket_group "$socket"
            continue
        fi
        [ "$socket" != /var/run/docker.sock ] || continue
        chown "$LOCAL_WHOAMI:$LOCAL_WHOAMI" "$socket"
        chmod 600 "$socket"
        # Single-socket mounts can create guest-local 0700 ancestors. Host
        # shares and the protected SSH directory retain their original modes.
        parent=$(dirname "$socket")
        while [[ "$parent" == "$home/"* ]]; do
            if [ "$parent" != "$ssh_directory" ] && [ "$(findmnt -n -o FSTYPE -T "$parent")" != virtiofs ]; then
                chown "$LOCAL_WHOAMI:$LOCAL_WHOAMI" "$parent"
                chmod u+rwx "$parent"
            fi
            parent=$(dirname "$parent")
        done
    done
}
