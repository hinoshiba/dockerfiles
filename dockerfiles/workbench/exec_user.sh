#!/bin/bash
set -eu

LOCAL_WHOAMI=${LOCAL_WHOAMI:-workbench}
LOCAL_HOME=${LOCAL_HOME:-/home/${LOCAL_WHOAMI}}

# A second `make`/exec may arrive while the first shell is initializing its home.
exec 9>/run/workbench-setup.lock
flock 9

# Apple shares the AI cache once and mounts SSH entries with individual access
# modes. Recreate the host's SSH symlinks in the guest without following them
# on the host or replacing a forwarded IdentityAgent socket at the same path.
if [ "${DOCKERFILES_ENGINE:-}" = apple ] && [ ! -e /run/workbench-apple-links.ready ] &&
    [ "$(findmnt -n -o TARGET -T "$LOCAL_HOME")" = / ]; then
    for name in .codex .codex-cstm .claude .claude.json; do
        if [ -e "${LOCAL_HOME}/.shared_ai_cache/$name" ] && [ ! -e "${LOCAL_HOME}/$name" ]; then
            ln -snfT ".shared_ai_cache/$name" "${LOCAL_HOME}/$name"
        fi
    done
    if [ -n "${DOCKERFILES_APPLE_SSH_LINKS:-}" ]; then
        ssh_dir="${LOCAL_HOME}/.host.ssh"
        if [ -L "$ssh_dir" ] || { [ -d "$ssh_dir" ] && [ "$(findmnt -n -o TARGET -T "$ssh_dir")" != / ]; }; then
            echo 'ERROR: SSH entry mounts need a guest-local directory.' >&2
            exit 1
        fi
        install -d -o root -g "${LOCAL_GID:-9001}" -m 750 "$ssh_dir"
        if [ "$DOCKERFILES_APPLE_SSH_LINKS" != '{}' ]; then
            python3 - "$ssh_dir" <<'PYLINK'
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
        fi
    fi
    touch /run/workbench-apple-links.ready
fi

# Explicit root mode still receives the shared directories and agent forwarding.
if [ "${WORKBENCH_ROOT:-}" = 1 ]; then
    [ "$#" -gt 0 ] || set -- /bin/bash
    if [ "$1" = /usr/local/bin/exec_user.sh ]; then shift; fi
    [ "$#" -gt 0 ] || set -- /bin/bash
    flock -u 9
    exec 9>&-
    exec "$@"
fi

LOCAL_HOSTNAME=${LOCAL_HOSTNAME:-container}
PATH_DOCKERFILES=${PATH_DOCKERFILES:-${LOCAL_HOME}/git/github.com/hinoshiba/dockerfiles}
USER_ID=${LOCAL_UID:-9001}
GROUP_ID=${LOCAL_GID:-9001}

exec_usershell() {
    cd "${LOCAL_HOME}"
    if [ "${1:-}" = /usr/local/bin/exec_user.sh ]; then shift; fi
    [ "$#" -gt 0 ] || set -- /bin/bash
    flock -u 9
    exec 9>&-
    exec sudo -H -u "${LOCAL_WHOAMI}" env \
        HOME="${LOCAL_HOME}" USER="${LOCAL_WHOAMI}" LOGNAME="${LOCAL_WHOAMI}" \
        SSH_AUTH_SOCK="${SSH_AUTH_SOCK:-}" \
        DOCKERFILES_SSH_AGENT_DISABLED="${DOCKERFILES_SSH_AGENT_DISABLED:-}" \
        DOCKERFILES_SSH_FILES_DISABLED="${DOCKERFILES_SSH_FILES_DISABLED:-}" \
        DOCKERFILES_DOCKER_SSH_SOCK="${DOCKERFILES_DOCKER_SSH_SOCK:-}" \
        PATH="${LOCAL_HOME}/.cargo/bin:/usr/local/go/bin:${PATH}" \
        PATH_DOCKERFILES="${PATH_DOCKERFILES}" "$@"
}

if getent passwd "${LOCAL_WHOAMI}" >/dev/null; then
    exec_usershell "$@"
fi

printf 'Starting with UID: %s, GID: %s\n' "$USER_ID" "$GROUP_ID"
getent group docker >/dev/null || groupadd docker
if [ -n "${LOCAL_DOCKER_GID:-}" ]; then
    groupmod -g "${LOCAL_DOCKER_GID}" docker
fi
useradd -u "$USER_ID" -o -m "${LOCAL_WHOAMI}"
groupmod -g "$GROUP_ID" "${LOCAL_WHOAMI}"
passwd -d "${LOCAL_WHOAMI}"
usermod -L "${LOCAL_WHOAMI}"
gpasswd -a "${LOCAL_WHOAMI}" docker
if [ "${DOCKERFILES_ENGINE:-}" = apple ] && [ -S /var/run/docker.sock ]; then
    chown root:docker /var/run/docker.sock
    chmod 660 /var/run/docker.sock
elif [ "${DOCKER_SOCKET_DISABLED:-}" != 1 ] && [ ! -S /var/run/docker.sock ]; then
    echo 'ERROR: Docker socket is missing; set docker_socket=n to disable Docker integration.' >&2
    exit 1
fi
chown -R "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" /etc/dotfiles
printf '%s ALL=NOPASSWD: ALL\n' "${LOCAL_WHOAMI}" > "/etc/sudoers.d/workbench-user"
chmod 440 /etc/sudoers.d/workbench-user

mkdir -p "${LOCAL_HOME}"
chown "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "${LOCAL_HOME}"
if [ "${LOCAL_HOME}" != "/home/${LOCAL_WHOAMI}" ]; then
    rm -rf "/home/${LOCAL_WHOAMI}"
    ln -s "${LOCAL_HOME}" "/home/${LOCAL_WHOAMI}"
    usermod -d "${LOCAL_HOME}" "${LOCAL_WHOAMI}"
fi
sudo -u "${LOCAL_WHOAMI}" cp /etc/dotfiles/bashrc "${LOCAL_HOME}/.bashrc"
{
    printf 'export LOCAL_HOSTNAME=%q\n' "${LOCAL_HOSTNAME}"
    printf 'export PATH_DOCKERFILES=%q\n' "${PATH_DOCKERFILES}"
    if [ -n "${SSH_AUTH_SOCK:-}" ]; then printf 'export SSH_AUTH_SOCK=%q\n' "${SSH_AUTH_SOCK}"; fi
    if [ -n "${DOCKERFILES_DOCKER_SSH_SOCK:-}" ]; then printf 'export DOCKERFILES_DOCKER_SSH_SOCK=%q\n' "${DOCKERFILES_DOCKER_SSH_SOCK}"; fi
} >> "${LOCAL_HOME}/.bashrc"
for socket in /var/run/docker.sock "${SSH_AUTH_SOCK:-}" "${SSH_AGENT_ALIAS:-}"; do
    [ -S "$socket" ] || continue
    if [ "${DOCKERFILES_ENGINE:-}" != apple ]; then
        # Docker bind mounts share the daemon's inode. Grant guest group
        # membership when required, without changing the host's socket.
        if sudo -u "${LOCAL_WHOAMI}" test -w "$socket"; then continue; fi
        socket_mode=$(stat -c '%a' "$socket")
        if (( 8#$socket_mode & 0020 )); then
            socket_group=$(stat -c '%g' "$socket")
            getent group "$socket_group" >/dev/null || groupadd -g "$socket_group" "socket-$socket_group"
            usermod -aG "$socket_group" "${LOCAL_WHOAMI}"
        fi
        if ! sudo -u "${LOCAL_WHOAMI}" test -w "$socket"; then
            echo "ERROR: Guest user cannot access $socket with its existing permissions." >&2
            exit 1
        fi
        continue
    fi
    [ "$socket" != /var/run/docker.sock ] || continue
    chown "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "$socket"
    chmod 600 "$socket"
    # Apple creates socket-only parent directories as root/0700.
    parent=$(dirname "$socket")
    while [[ "$parent" == "${LOCAL_HOME}/"* ]]; do
        if [ "$parent" != "${LOCAL_HOME}/.host.ssh" ] && [ "$(findmnt -n -o FSTYPE -T "$parent")" != virtiofs ]; then
            chown "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "$parent"
            chmod u+rwx "$parent"
        fi
        parent=$(dirname "$parent")
    done
done

for directory in .cargo .rustup; do
    mv "/root/${directory}" "${LOCAL_HOME}/${directory}"
    chown -R "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "${LOCAL_HOME}/${directory}"
done
for name in vimrc screenrc selected_editor gitignore_global; do
    ln -sf "/etc/dotfiles/${name}" "${LOCAL_HOME}/.${name}"
done
cp -r /var/dotfiles/.vim "${LOCAL_HOME}/.vim"
chown -R "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "${LOCAL_HOME}/.vim"
if [ -d "${LOCAL_HOME}/.host.ssh" ]; then
    ln -s "${LOCAL_HOME}/.host.ssh" "${LOCAL_HOME}/.ssh"
fi

for directory in bash vim screen-log; do
    sudo -u "${LOCAL_WHOAMI}" mkdir -p "${LOCAL_HOME}/.shared_cache/${directory}"
done
sudo -u "${LOCAL_WHOAMI}" touch "${LOCAL_HOME}/.shared_cache/bash/bash_history" "${LOCAL_HOME}/.shared_cache/vim/viminfo"
chmod 600 "${LOCAL_HOME}/.shared_cache/bash/bash_history"
ln -s "${LOCAL_HOME}/.shared_cache/bash/bash_history" "${LOCAL_HOME}/.bash_history"
ln -s "${LOCAL_HOME}/.shared_cache/vim/viminfo" "${LOCAL_HOME}/.viminfo"

# Only change the guest-created GPG directory. Mounted keys/keyrings are RO;
# chmod/chown on those may fail or alter host permissions through file sharing.
if [ -d "${LOCAL_HOME}/.gnupg" ]; then
    chown "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "${LOCAL_HOME}/.gnupg"
    chmod 700 "${LOCAL_HOME}/.gnupg"
fi
if [ -f "${LOCAL_HOME}/.gitconfig.add" ]; then
    sudo -u "${LOCAL_WHOAMI}" cp "${LOCAL_HOME}/.gitconfig.add" "${LOCAL_HOME}/.gitconfig"
    sudo -u "${LOCAL_WHOAMI}" chmod 600 "${LOCAL_HOME}/.gitconfig"
    sudo -H -u "${LOCAL_WHOAMI}" git config --global --add --bool push.autoSetupRemote true
    sudo -H -u "${LOCAL_WHOAMI}" git config --global url."git@github.com:".insteadOf "https://github.com/"
    sudo -H -u "${LOCAL_WHOAMI}" git config --global core.excludesfile "${LOCAL_HOME}/.gitignore_global"
fi
if [ ! -f "${LOCAL_HOME}/.screen_layout" ]; then
    ln -s /etc/dotfiles/screen_layout "${LOCAL_HOME}/.screen_layout"
fi
exec_usershell "$@"
