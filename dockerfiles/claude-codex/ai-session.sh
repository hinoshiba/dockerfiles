#!/bin/bash
# Shared by image startup and Make attach, including attach to older images.
prepare_ai_session() {
	local rustup_home
	guest_bins="$user_home/.local/bin:$user_home/.cargo/bin:/opt/workbench-tools/cargo/bin:/usr/local/go/bin"
	# Cargo installs into the guest home. Rustup can use the image's toolchain
	# without copying it or granting the guest write access to shared binaries.
	rustup_home=${RUSTUP_HOME:-$user_home/.rustup}
	if [[ -z ${RUSTUP_HOME:-} && ! -f $rustup_home/settings.toml && ! -d $rustup_home/toolchains ]]; then
		rustup_home=/opt/workbench-tools/rustup
	fi
	tool_env=()
	case "${AI_TOOLS:-latest}" in
		latest) guest_bins="$guest_bins:/run/dockerfiles-codex/bin" ;;
		cached|refresh) tool_env=(DISABLE_AUTOUPDATER=1) ;;
		on-demand|on-demand-latest)
			guest_bins="/run/dockerfiles-ai:$guest_bins"
			tool_env=("AI_TOOLS=$AI_TOOLS" "SKILLS_BOOTSTRAP=${SKILLS_BOOTSTRAP:-}"
				"SKILLS_REFRESH=${SKILLS_REFRESH:-}" "ECC_BOOTSTRAP=${ECC_BOOTSTRAP:-}")
			if [[ $AI_TOOLS == on-demand ]]; then tool_env+=(DISABLE_AUTOUPDATER=1); fi
			;;
	esac
	tool_env+=("RUSTUP_HOME=$rustup_home")
}

function exec_usershell() {
	cd "${WORK_DIR}"
	exec sudo -H -u "${LOCAL_WHOAMI}" env \
		HOME="$user_home" \
		USER="${LOCAL_WHOAMI}" \
		LOGNAME="${LOCAL_WHOAMI}" \
		SSH_AUTH_SOCK="${SSH_AUTH_SOCK:-}" \
		DOCKERFILES_SSH_AGENT_DISABLED="${DOCKERFILES_SSH_AGENT_DISABLED:-}" \
		DOCKERFILES_SSH_FILES_DISABLED="${DOCKERFILES_SSH_FILES_DISABLED:-}" \
		DOCKERFILES_DOCKER_SSH_SOCK="${DOCKERFILES_DOCKER_SSH_SOCK:-}" \
		PATH="$guest_bins:$PATH" "${tool_env[@]}" \
		bash -c 'cd "$1" || exit 1; shift; exec "$@"' bash "${WORK_DIR}" "$@"
}
