#!/bin/bash
set -eu
source /usr/local/lib/dockerfiles/guest-init.sh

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
    stage_apple_ssh_files "$LOCAL_HOME/.host.ssh"
    touch /run/workbench-apple-links.ready
fi

if [ "${DOCKERFILES_ENGINE:-}" = apple ]; then
    export LOCAL_HOME
    export DOCKERFILES_WORKBENCH_HOME_ALIAS="/home/$LOCAL_WHOAMI"
    export DOCKERFILES_GUEST_SSH_SOCK="${SSH_AUTH_SOCK:-}"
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

exec_usershell() {
    local socket_generation=docker
    if [ "${DOCKERFILES_ENGINE:-}" = apple ]; then
        # The account persists across VM restarts, but Apple recreates the socket inodes.
        read -r socket_generation </proc/sys/kernel/random/boot_id
    fi
    if [[ ! -f /run/workbench-sockets.ready || $(</run/workbench-sockets.ready) != "$socket_generation" ]]; then
        stage_guest_sockets "$LOCAL_HOME" "$LOCAL_HOME/.host.ssh" required
        if [ "${DOCKERFILES_ENGINE:-}" = apple ] && [ -S /run/dockerfiles-native.sock ]; then
            chown "${LOCAL_UID:-9001}:${LOCAL_GID:-9001}" /run/dockerfiles-native.sock
            chmod 600 /run/dockerfiles-native.sock
        fi
        printf '%s\n' "$socket_generation" > /run/workbench-sockets.ready
    fi
    cd "${LOCAL_HOME}"
    if [ "${1:-}" = /usr/local/bin/exec_user.sh ]; then shift; fi
    [ "$#" -gt 0 ] || set -- /bin/bash
    flock -u 9
    exec 9>&-
    exec sudo -H -u "${LOCAL_WHOAMI}" env \
        HOME="${LOCAL_HOME}" LOCAL_HOME="${LOCAL_HOME}" USER="${LOCAL_WHOAMI}" LOGNAME="${LOCAL_WHOAMI}" \
        DOCKERFILES_WORKBENCH_HOME_ALIAS="${DOCKERFILES_WORKBENCH_HOME_ALIAS:-}" \
        DOCKERFILES_ROOTLESS_DOCKER_SOCKET="${DOCKERFILES_ROOTLESS_DOCKER_SOCKET:-}" \
        SSH_AUTH_SOCK="${SSH_AUTH_SOCK:-}" \
        SSH_AGENT_ALIAS="${SSH_AGENT_ALIAS:-}" \
        DOCKERFILES_SSH_AGENT_DISABLED="${DOCKERFILES_SSH_AGENT_DISABLED:-}" \
        DOCKERFILES_SSH_FILES_DISABLED="${DOCKERFILES_SSH_FILES_DISABLED:-}" \
        DOCKERFILES_GUEST_SSH_SOCK="${DOCKERFILES_GUEST_SSH_SOCK:-}" \
        DOCKERFILES_DOCKER_SSH_EXPLICIT="${DOCKERFILES_DOCKER_SSH_EXPLICIT:-}" \
        DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE="${DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE:-}" \
        DOCKERFILES_DOCKER_SSH_SOCK="${DOCKERFILES_DOCKER_SSH_SOCK:-}" \
        PATH="${LOCAL_HOME}/.cargo/bin:/usr/local/go/bin:${PATH}" \
        DOCKERFILES_DOCKER_ROUTING="${DOCKERFILES_DOCKER_ROUTING:-}" \
        WORKBENCH_DOCKER_BACKEND="${WORKBENCH_DOCKER_BACKEND:-auto}" \
        PATH_DOCKERFILES="${PATH_DOCKERFILES}" "$@"
}

if getent passwd "${LOCAL_WHOAMI}" >/dev/null; then
    exec_usershell "$@"
fi

create_guest_user
usermod -aG workbench-tools "$LOCAL_WHOAMI"
chown -R "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" /etc/dotfiles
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
# COPY creates the root of each toolkit directory with mode 0755. Cargo and
# rustup write state there; only these two directory inodes need a new owner.
for directory in .cargo .rustup; do
    chown --dereference "$LOCAL_WHOAMI:$LOCAL_WHOAMI" "/root/$directory"
    mv -T "/root/$directory" "$LOCAL_HOME/$directory"
done
for name in vimrc screenrc selected_editor gitignore_global; do
    ln -sf "/etc/dotfiles/${name}" "${LOCAL_HOME}/.${name}"
done
ln -s /var/dotfiles/.vim "$LOCAL_HOME/.vim"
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
