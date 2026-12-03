#!/bin/bash
# Run inside a disposable Ubuntu container with /fixture/exec_user.sh (the AI entrypoint).
set -euo pipefail

export LOCAL_WHOAMI=ai_fixture LOCAL_UID=1777 LOCAL_GID=1777 DOCKERFILES_ENGINE=apple
export DOCKER_SOCKET_DISABLED=1 DOCKERFILES_GPG_FILES_DISABLED=1 AI_TOOLS=on-demand WORK_DIR='/tmp/AI work'
if [ -z "${SSH_AGENT_ALIAS:-}" ]; then export DOCKERFILES_SSH_AGENT_DISABLED=1; fi
user_home="/home/${LOCAL_WHOAMI}"
mkdir -p "$WORK_DIR"
test -r /fixture/exec_user.sh
mountpoint -q "$user_home/.codex"
mountpoint -q "$user_home/.codex-cstm"
test -f "$user_home/.codex/sentinel"

# This test runs the real entrypoint, then only local compiler commands.
printf '%s\n' 'touch "$HOME/.fixture-bootstrap"' > /usr/local/bin/setup_skills.sh

owner=$(stat -c '%u:%g' "$user_home/.codex/sentinel")
test "$owner" != "$LOCAL_UID:$LOCAL_GID"
# Mount preparation may already have created an empty user toolchain directory.
install -d -o "$LOCAL_UID" -g "$LOCAL_GID" "$user_home/.rustup"
bash /fixture/exec_user.sh bash -eu -c '
    test "$(id -u):$(id -g)" = 1777:1777
    test "${DOCKER_SOCKET_DISABLED:-}" = 1
    test "$(sudo -n printenv DOCKER_SOCKET_DISABLED)" = 1
    test "${DOCKERFILES_GPG_FILES_DISABLED:-}" = 1
    test "$(sudo -n printenv DOCKERFILES_GPG_FILES_DISABLED)" = 1
    if [ -S "$HOME/.ssh/agent.sock" ]; then
        test ! -w "$HOME/.ssh"
        test ! -w "$HOME/.ssh/known_hosts"
        test -f "$HOME/.ssh/known_hosts"
        SSH_AUTH_SOCK="$HOME/.ssh/agent.sock" ssh-add -T "$HOME/.codex/fixture.pub"
    else
        test "$DOCKERFILES_SSH_AGENT_DISABLED" = 1
    fi
    test "$PWD" = "/tmp/AI work"
    test -f "$HOME/.fixture-bootstrap"
    bash /fixture/compilers.sh
    sysroot=$(rustc --print sysroot)
    export RUSTUP_HOME="$HOME/.rustup"
    rustup toolchain link private-test "$sysroot"
    rustup default private-test
    touch "$HOME/.profile" "$HOME/.codex/from-guest"
    test "$(cat "$HOME/.codex-cstm/setting")" = shared
    if (echo changed >> "$HOME/.codex-cstm/setting") 2>/dev/null; then exit 1; fi
'
bash /fixture/exec_user.sh bash -eu -c '
    test "$RUSTUP_HOME" = "$HOME/.rustup"
    test "$(rustup show active-toolchain | cut -d" " -f1)" = private-test
    rustc --version
'
test "$(stat -c '%u:%g' "$user_home/.codex/sentinel")" = "$owner"
echo 'AI user, cwd, profiles, read-only config and pre-existing shared file ownership passed.'
