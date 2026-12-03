#!/bin/bash
# Run inside an Apple workbench with its Docker Desktop socket and shared ~/work.
set -euo pipefail

workspace=$(mktemp -d "$HOME/work/template smoke.XXXXXXXX")
agent_container=''
agent_volume=''
cleanup() {
    if [[ -n $agent_container ]]; then docker rm -f "$agent_container" >/dev/null; fi
    if [[ -n $agent_volume ]]; then docker volume rm "$agent_volume" >/dev/null; fi
    rm -rf "$workspace"
}
trap cleanup EXIT
uid=$(id -u)
gid=$(id -g)
test "$uid" != 0
export HOME="$workspace/fixture home"
mkdir -p "$HOME"
unset DOCKERFILES_SSH_AGENT_DISABLED DOCKERFILES_SSH_FILES_DISABLED DOCKERFILES_DOCKER_SSH_SOCK SSH_AUTH_SOCK
generator=${TEMPLATE_COMMAND:-template}
for language in go node rust python; do
    mkdir "$workspace/$language"
    cd "$workspace/$language"
    "$generator" "$language"
    make help >/dev/null
    case "$language" in
        go)
            make d-modinit PKG_NAME=example.test/fixture
            mkdir -p cmd/hello
            printf '%s\n' 'package main' 'import "fmt"' 'func main(){ fmt.Print("hello") }' > cmd/hello/main.go
            printf '%s\n' 'package main' 'import "testing"' 'func TestFixture(t *testing.T) {}' > cmd/hello/main_test.go
            make d-mod d-test d-build
            # The built executable targets Linux. Execute it in the same image.
            printf '%s\n' 'test "$(./bin/hello)" = hello' | make d-attach
            test "$(stat -c %u bin/hello)" = "$uid"
            make d-clean
            printf '%s\n' 'test ! -e bin/hello' | make d-attach
            if make d-clean OUTPUT_PATH=. >/dev/null 2>&1; then exit 1; fi
            test -s cmd/hello/main.go
            ;;
        node)
            make d-attach <<'NODE'
node -e "require('fs').writeFileSync('owner', String(process.getuid()))"
NODE
            test "$(cat owner)" = "$uid"
            ;;
        rust)
            echo 'fn main() { print!("rust"); }' > hello.rs
            printf '%s\n' 'set -e; rustc hello.rs -o hello; test "$(./hello)" = rust' | make d-attach
            test "$(stat -c %u hello)" = "$uid"
            ;;
        python)
            mkdir tests
            echo 'import os' > tests/test_fixture.py
            printf 'def test_uid():\n    assert os.getuid() == %s\n' "$uid" >> tests/test_fixture.py
            make d-test COOLDOWN_DAYS=14
            ;;
    esac
done

# Keep the signing key and socket inside Docker's VM. Only its public half is
# written to the project, so the test never contacts a personal SSH agent.
cd "$workspace/go"
missing="$workspace/missing-agent.sock"
if DOCKERFILES_DOCKER_SSH_SOCK="$missing" make d-attach </dev/null >/dev/null 2>&1; then exit 1; fi
test ! -e "$missing"
agent_volume=$(docker volume create)
image=golang:$(awk '/^VERSION \?= / {print $3}' Makefile)
agent_container=$(docker run --rm -d --volume "$agent_volume:/agent" --volume "$PWD:/src" \
    --entrypoint sleep "$image" infinity)
docker exec "$agent_container" /bin/bash -eu -c '
    if ! getent group "$2" >/dev/null; then groupadd -g "$2" fixture; fi
    if ! getent passwd "$1" >/dev/null; then useradd -M -u "$1" -g "$2" fixture; fi
    install -d -m 700 -o "$1" -g "$2" /agent/private
' -- "$uid" "$gid"
docker exec --user "$uid:$gid" "$agent_container" /bin/bash -eu -c '
    export SSH_AUTH_SOCK=/agent/private/socket
    ssh-agent -a "$SSH_AUTH_SOCK" >/dev/null
    ssh-keygen -q -N "" -t ed25519 -f /tmp/key
    ssh-add /tmp/key >/dev/null 2>&1
    cp /tmp/key.pub /src/disposable.pub
'
test -s disposable.pub
agent_directory=$(docker volume inspect --format '{{.Mountpoint}}' "$agent_volume")
export DOCKERFILES_DOCKER_SSH_SOCK="$agent_directory/private/socket"
mkdir "$HOME/.ssh"
touch "$HOME/.ssh/config" "$HOME/.ssh/known_hosts" "$HOME/.ssh/private-fixture" "$HOME/.gitconfig"
printf '%s\n' 'set -e; ssh-add -T disposable.pub; test -f "$HOME/.ssh/config"; test ! -w "$HOME/.ssh/config"; test -f "$HOME/.gitconfig"; test ! -w "$HOME/.gitconfig"' | make d-attach
restricted='set -e; test "$DOCKERFILES_SSH_FILES_DISABLED" = 1; test ! -e "$HOME/.ssh/config"; test ! -e "$HOME/.ssh/known_hosts"; test ! -e "$HOME/.ssh/private-fixture"; ssh-add -T disposable.pub'
printf '%s\n' "$restricted" | make d-attach ssh_files=n
printf '%s\n' "$restricted" | DOCKERFILES_SSH_FILES_DISABLED=1 make d-attach ssh_files=y

# Keep the agent process running as the project UID while varying only the
# forwarded socket's permissions, as a VM-side bridge can do.
check_signing_groups() {
    printf 'set -e\ntest "$(id -G)" = "%s"\nssh-add -T disposable.pub\n' "$1" | make d-attach
}
socket_group=0
if [[ $gid == 0 ]]; then socket_group=65534; fi
docker exec "$agent_container" chown "0:$socket_group" /agent/private/socket
docker exec "$agent_container" chmod 666 /agent/private/socket
check_signing_groups "$gid"
docker exec "$agent_container" chmod 660 /agent/private/socket
check_signing_groups "$gid $socket_group"
docker exec "$agent_container" chmod 600 /agent/private/socket
if make d-attach </dev/null >"$workspace/permission-check.log" 2>&1; then exit 1; fi
grep -Fq 'project user cannot write to the configured SSH agent socket' "$workspace/permission-check.log"
printf 'All four generated projects and disposable agent signing passed.\n'
