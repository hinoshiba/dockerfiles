#!/bin/bash
set -eu

if [ "$#" -eq 0 ]; then
	set -- /bin/bash
fi

function update_latest_tools() {
	command -v npm > /dev/null || {
		echo "ERROR: npm not found; cannot update codex" >&2
		exit 1
	}
	echo "Updating codex..."
	npm install -g @openai/codex@latest
	hash -r

	echo "Updating claude..."
	sudo -iu "${LOCAL_WHOAMI}" bash -o pipefail -c "curl -fsSL https://claude.ai/install.sh | bash"
}

function setup_startup_tools() {
	local profile
	case "${AI_TOOLS:-latest}" in
		latest) update_latest_tools ;;
		cached|refresh)
			command -v codex >/dev/null || { echo "The AI image must contain codex." >&2; exit 1; }
			sudo -H -u "${LOCAL_WHOAMI}" python3 /usr/local/bin/setup_cached_claude.py "${AI_TOOLS}"
			tool_env=(DISABLE_AUTOUPDATER=1)
			;;
		*) echo 'AI_TOOLS must be latest, cached, or refresh.' >&2; exit 1 ;;
	esac
	for profile in "${user_home}/.bashrc" "${user_home}/.profile"; do
		grep -qxF 'export PATH="${HOME}/.local/bin:$PATH"' "$profile" 2>/dev/null || \
			printf '%s\n' 'export PATH="${HOME}/.local/bin:$PATH"' | sudo -u "${LOCAL_WHOAMI}" tee -a "$profile" >/dev/null
	done

	echo "Setting up standard skills (claude/codex plugins)..."
	sudo -iu "${LOCAL_WHOAMI}" env \
		HOME="/home/${LOCAL_WHOAMI}" \
		PATH="$guest_path" "${tool_env[@]}" \
		SKILLS_BOOTSTRAP="${SKILLS_BOOTSTRAP:-}" \
		SKILLS_REFRESH="${SKILLS_REFRESH:-}" \
		ECC_BOOTSTRAP="${ECC_BOOTSTRAP:-}" \
		bash /usr/local/bin/setup_skills.sh || true
}

function exec_usershell() {
	cd "${WORK_DIR}"
	exec sudo -H -u "${LOCAL_WHOAMI}" env \
		HOME="/home/${LOCAL_WHOAMI}" \
		USER="${LOCAL_WHOAMI}" \
		LOGNAME="${LOCAL_WHOAMI}" \
		SSH_AUTH_SOCK="${SSH_AUTH_SOCK:-}" \
		DOCKERFILES_SSH_AGENT_DISABLED="${DOCKERFILES_SSH_AGENT_DISABLED:-}" \
		DOCKERFILES_SSH_FILES_DISABLED="${DOCKERFILES_SSH_FILES_DISABLED:-}" \
		DOCKERFILES_DOCKER_SSH_SOCK="${DOCKERFILES_DOCKER_SSH_SOCK:-}" \
		PATH="$guest_path" "${tool_env[@]}" \
		bash -c 'cd "$1" || exit 1; shift; exec "$@"' bash "${WORK_DIR}" "$@"
}

function notice_codex_setup() {
	# Show a reminder to finish wiring cc-plugin-codex inside Codex.
	# Only relevant when launching Codex, only while the one-time step is pending.
	local cmd="${1:-}"
	if [ "${cmd}" != "codex" ]; then
		return 0
	fi

	local codex_home="/home/${LOCAL_WHOAMI}/.codex"
	if [ ! -f "${codex_home}/.cc-plugin-codex.bootstrap" ]; then
		return 0
	fi
	if [ -f "${codex_home}/.cc-plugin-codex.ready" ]; then
		return 0
	fi

	cat <<'EOF'

============================================================
 [skills] cc-plugin-codex (Codex -> Claude Code) is installed.

   One-time step: run   $cc:setup   inside Codex to finish wiring.
   After that you can use:  $cc:review  $cc:rescue  $cc:status ...

   To silence this reminder once done:
     touch ~/.codex/.cc-plugin-codex.ready
============================================================

EOF
}

USER_ID=${LOCAL_UID:-9001}
GROUP_ID=${LOCAL_GID:-9001}
user_home="/home/${LOCAL_WHOAMI}"

if ! getent passwd "${LOCAL_WHOAMI}" > /dev/null; then
	echo "Starting with UID : $USER_ID, GID: $GROUP_ID"
	getent group docker >/dev/null || groupadd docker
	test -z "${LOCAL_DOCKER_GID:-}" || groupmod -g "${LOCAL_DOCKER_GID}" docker
	useradd -u "$USER_ID" -o -m "${LOCAL_WHOAMI}"
	groupmod -g "$GROUP_ID" "${LOCAL_WHOAMI}"
	usermod -L "${LOCAL_WHOAMI}"
	gpasswd -a "${LOCAL_WHOAMI}" docker
	echo "${LOCAL_WHOAMI} ALL=NOPASSWD: ALL" | sudo EDITOR='tee -a' visudo
fi

# Mounts under /home may cause the runtime to create the guest home as root
# before useradd. Leave ownership of every host-mounted cache and profile intact.
if [ "$(findmnt -n -o TARGET -T "$user_home")" = / ]; then
	chown "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "$user_home"
fi

if [ "${DOCKERFILES_ENGINE:-}" = apple ] && [ "$(findmnt -n -o TARGET -T "$user_home")" = / ]; then
    if [ -n "${DOCKERFILES_APPLE_SSH_LINKS:-}" ]; then
        ssh_dir="${user_home}/.ssh"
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
fi

if [ "${DOCKERFILES_ENGINE:-}" = apple ] && [ -S /var/run/docker.sock ]; then
	chown root:docker /var/run/docker.sock
	chmod 660 /var/run/docker.sock
elif [ "${DOCKER_SOCKET_DISABLED:-}" != 1 ] && [ ! -S /var/run/docker.sock ] && [ -n "${DOCKERFILES_ENGINE:-}" ]; then
	echo 'ERROR: Docker socket is missing; set docker_socket=n to disable Docker integration.' >&2
	exit 1
fi
if [ -n "${SSH_AUTH_SOCK:-}" ]; then
	printf -v ssh_export 'export SSH_AUTH_SOCK=%q' "${SSH_AUTH_SOCK}"
	if ! grep -qxF "$ssh_export" "${user_home}/.bashrc" 2>/dev/null; then
		printf '%s\n' "$ssh_export" | sudo -u "${LOCAL_WHOAMI}" tee -a "${user_home}/.bashrc" >/dev/null
	fi
fi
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
	while [[ "$parent" == "${user_home}/"* ]]; do
		if [ "$parent" != "${user_home}/.ssh" ] && [ "$(findmnt -n -o FSTYPE -T "$parent")" != virtiofs ]; then
			chown "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "$parent"
			chmod u+rwx "$parent"
		fi
		parent=$(dirname "$parent")
	done
done
if [ -d "${user_home}/.host.ssh" ] && [ ! -e "${user_home}/.ssh" ]; then
	sudo -u "${LOCAL_WHOAMI}" ln -s "${user_home}/.host.ssh" "${user_home}/.ssh"
fi

guest_path="${user_home}/.local/bin:${PATH}"
tool_env=()
setup_startup_tools

notice_codex_setup "$@"
exec_usershell "$@"
