#!/bin/bash
set -eu
source /usr/local/lib/dockerfiles/guest-init.sh
source /usr/local/lib/dockerfiles/ai-session.sh

if [ "$#" -eq 0 ]; then
	set -- /bin/bash
fi

function setup_guest_skills() {
	local scope=$1
	local -a skill_env=("HOME=$user_home" "WORK_DIR=${WORK_DIR:-}")
	if [[ ( $scope == claude || $scope == all ) && ${CLAUDE_CODE_PLUGIN_PREFER_HTTPS+x} ]]; then
		skill_env+=("CLAUDE_CODE_PLUGIN_PREFER_HTTPS=$CLAUDE_CODE_PLUGIN_PREFER_HTTPS")
	fi
	sudo -iu "${LOCAL_WHOAMI}" env \
		"${skill_env[@]}" \
		PATH="$guest_bins:$PATH" RUSTUP_HOME="$rustup_home" "${tool_env[@]}" \
		SKILLS_BOOTSTRAP="${SKILLS_BOOTSTRAP:-}" \
		SKILLS_REFRESH="${SKILLS_REFRESH:-}" \
		DOCKERFILES_AI_PLUGIN_SEEDS="${DOCKERFILES_AI_PLUGIN_SEEDS:-}" \
		ECC_BOOTSTRAP="${ECC_BOOTSTRAP:-}" \
		bash /usr/local/bin/setup_skills.sh "$scope" || \
		echo "[skills] $scope setup incomplete; retrying on next start." >&2
}

function install_latest_tool_and_plugins() {
	local tool=$1 prefix=$2
	sudo -H -u "${LOCAL_WHOAMI}" env \
		DOCKERFILES_AI_PACKAGE_SEEDS="${DOCKERFILES_AI_PACKAGE_SEEDS:-}" \
		DOCKERFILES_AI_DIRECT_SEEDS="${DOCKERFILES_AI_DIRECT_SEEDS:-}" \
		DOCKERFILES_AI_DEFAULT_RESOLVER="${DOCKERFILES_AI_DEFAULT_RESOLVER:-}" \
		/usr/local/libexec/install-latest-ai "$tool" "$prefix" || return $?
	echo "[ai] $tool CLI installation finished."
	setup_guest_skills "$tool"
}

function update_latest_tools() {
	command -v npm > /dev/null || {
		echo "ERROR: npm not found; cannot update codex" >&2
		exit 1
	}
	local codex_prefix=/run/dockerfiles-codex
	install -d -m 700 -o "${LOCAL_WHOAMI}" "$codex_prefix"
	# The installers have separate prefixes. Codex writes its own plugin state;
	# the two Claude marketplaces and ECC stay in the same sequential worker.
	echo "Updating Claude and Codex..."
	install_latest_tool_and_plugins claude "$user_home/.local" &
	local claude_install=$! status=0
	install_latest_tool_and_plugins codex "$codex_prefix" || status=$?
	wait "$claude_install" || status=$?
	[[ $status == 0 ]] || return "$status"
	hash -r
}

function setup_startup_tools() {
	local profile path_export
	local skills_scope=all
	case "${AI_TOOLS:-latest}" in
		latest)
			update_latest_tools
			skills_scope=local
			;;
		cached|refresh)
			command -v codex >/dev/null || { echo "The AI image must contain codex." >&2; exit 1; }
			sudo -H -u "${LOCAL_WHOAMI}" python3 /usr/local/bin/setup_cached_claude.py "${AI_TOOLS}"
			;;
		on-demand|on-demand-latest)
			# This per-VM directory contains only the guest's two command links.
			# Each link switches to the real executable after first use.
			local stage=/run/dockerfiles-ai tool
			install -d -m 700 -o "${LOCAL_WHOAMI}" "$stage"
			for tool in claude codex; do
				sudo -u "${LOCAL_WHOAMI}" ln -sfT /usr/local/libexec/ai-on-demand "$stage/$tool"
			done
			if [[ $AI_TOOLS == on-demand-latest ]]; then
				sudo -u "${LOCAL_WHOAMI}" rm -f -- "$stage/codex.installed" "$stage/claude.installed"
			fi
			skills_scope=local
			;;
		*) echo 'AI_TOOLS must be latest, cached, refresh, on-demand, or on-demand-latest.' >&2; exit 1 ;;
	esac
	printf -v path_export 'export PATH=%q:"$PATH"' "$guest_bins"
	for profile in "${user_home}/.bashrc" "${user_home}/.profile"; do
		grep -qxF "$path_export" "$profile" 2>/dev/null || \
			printf '%s\n' "$path_export" | sudo -u "${LOCAL_WHOAMI}" tee -a "$profile" >/dev/null
	done

	if [[ ${AI_TOOLS:-latest} != latest ]]; then
		echo "Setting up standard skills (claude/codex plugins)..."
	fi
	setup_guest_skills "$skills_scope"
	if [[ ${AI_TOOLS:-latest} == latest ]]; then
		case "${SKILLS_BOOTSTRAP:-1}" in
			0|no|NO|false|FALSE|off|OFF) ;;
			*) echo '[skills] Standard skills bootstrap complete.' ;;
		esac
	fi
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

user_home="/home/${LOCAL_WHOAMI}"

if ! getent passwd "${LOCAL_WHOAMI}" > /dev/null; then
    create_guest_user
fi

# Mounts under /home may cause the runtime to create the guest home as root
# before useradd. Leave ownership of every host-mounted cache and profile intact.
if [ "$(findmnt -n -o TARGET -T "$user_home")" = / ]; then
	chown "${LOCAL_WHOAMI}:${LOCAL_WHOAMI}" "$user_home"
fi

if [ "${DOCKERFILES_ENGINE:-}" = apple ] && [ "$(findmnt -n -o TARGET -T "$user_home")" = / ]; then
    stage_apple_ssh_files "$user_home/.ssh"
fi

if [ -n "${SSH_AUTH_SOCK:-}" ]; then
	printf -v ssh_export 'export SSH_AUTH_SOCK=%q' "${SSH_AUTH_SOCK}"
	if ! grep -qxF "$ssh_export" "${user_home}/.bashrc" 2>/dev/null; then
		printf '%s\n' "$ssh_export" | sudo -u "${LOCAL_WHOAMI}" tee -a "${user_home}/.bashrc" >/dev/null
	fi
fi
# Standalone AI images have no launcher to provide a Docker endpoint.
docker_required=optional
if [ -n "${DOCKERFILES_ENGINE:-}" ]; then docker_required=required; fi
stage_guest_sockets "$user_home" "$user_home/.ssh" "$docker_required"
if [ -d "${user_home}/.host.ssh" ] && [ ! -e "${user_home}/.ssh" ]; then
	sudo -u "${LOCAL_WHOAMI}" ln -s "${user_home}/.host.ssh" "${user_home}/.ssh"
fi

prepare_ai_session
setup_startup_tools

notice_codex_setup "$@"
exec_usershell "$@"
