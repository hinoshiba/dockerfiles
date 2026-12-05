#!/usr/bin/env bash
set -euo pipefail
: "${ROOTLESS_WORKBENCH_IMAGE:?set the pinned Workbench image}"
: "${DOCKER_HOST:?select a local rootless Docker daemon}"
security=$(docker info --format '{{json .SecurityOptions}}')
python3 -c 'import json,sys; sys.exit("name=rootless" not in json.loads(sys.argv[1]))' "$security"
daemon_id=$(docker info --format '{{.ID}}')
socket_path=${DOCKER_HOST#unix://}
[[ -S $socket_path && -O $socket_path ]]
[[ $ROOTLESS_WORKBENCH_IMAGE == */workbench:* ]]
owner=${ROOTLESS_WORKBENCH_IMAGE%/workbench:*}
tag=${ROOTLESS_WORKBENCH_IMAGE#*/workbench:}
docker image inspect "$ROOTLESS_WORKBENCH_IMAGE" >/dev/null

temporary=$(mktemp -d)
trap 'rm -rf -- "$temporary"' EXIT
mkdir -p "$temporary/home/Downloads" "$temporary/shared"
export HOME="$temporary/home"
project="$temporary/shared"
mkdir -p "$HOME/git/fixture"
cp -R Makefile scripts "$HOME/git/fixture/"
printf 'private-input' > "$project/input"
chmod 600 "$project/input"
printf 'read-only' > "$HOME/Downloads/readonly"
make_args=(test target=workbench auto_install=n "creater=$owner" "tag=$tag"
           "mount=$project" "work_dir=$project" ssh_agent=n ssh_files=n gpg_files=n)

# /proc/UID mappings make a host-owned 0600 file root-owned in the guest.
cat > "$project/default.sh" <<'GUEST'
set -eu
test "$(id -u)" = "$1"
test "$(stat -c %u "$2/input")" = 0
test ! -w "$2/input"
test "$(docker info --format '{{.ID}}')" = "$3"
printf 'non-root Workbench and nested daemon passed\n'
GUEST
chmod 644 "$project/default.sh"
# The bind directory itself must be traversable by a non-owner in the user namespace.
chmod 755 "$project"
printf -v default_command 'sh %q %q %q %q' "$project/default.sh" "$(id -u)" "$project" "$daemon_id"
if ! make "${make_args[@]}" "cmd=$default_command" > "$temporary/guest.log" 2>&1; then
    # Older images initialize the private host-owned cache as the guest user.
    # Accept only that known limitation; an engine, mount, or command failure
    # otherwise needs investigation.
    cat "$temporary/guest.log"
    grep -F "$HOME/.shared_cache" "$temporary/guest.log" | grep -F 'Permission denied' >/dev/null
    test "$(stat -c '%u:%a' "$HOME/.shared_cache")" = "$(id -u):700"
else
    cat "$temporary/guest.log"
fi
cat > "$project/daemon.sh" <<'GUEST'
test "$(docker info --format '{{.ID}}')" = "$1"
GUEST
printf -v daemon_command 'sh %q %q' "$project/daemon.sh" "$daemon_id"
make "${make_args[@]}" root=y "cmd=$daemon_command"

cat > "$project/nested.sh" <<'GUEST'
set -eu
project=$1 owner=$2 tag=$3 daemon_id=$4
# In a namespace-root shell HOME normally points to /root. For Make use
# the existing shared home so its bind sources also exist on the daemon.
export HOME="$LOCAL_HOME"
nested=(make -C "$HOME/git/fixture" test target=workbench root=y auto_install=n
        "creater=$owner" "tag=$tag" "mount=$project" "work_dir=$project" ssh_files=n ssh_agent=n gpg_files=n)
"${nested[@]}" "cmd=sh '$project/daemon.sh' '$daemon_id' && printf child-make > '$project/make-result'"
"${nested[@]}" docker_socket=n 'cmd=test ! -S /var/run/docker.sock && test -z "${DOCKERFILES_ROOTLESS_DOCKER_SOCKET:-}"'
GUEST
printf -v nested_command 'bash %q %q %q %q %q' "$project/nested.sh" "$project" "$owner" "$tag" "$daemon_id"
make "${make_args[@]}" root=y "cmd=$nested_command"
test "$(cat "$project/make-result")" = child-make
test "$(stat -c %u "$project/make-result")" = "$(id -u)"
printf 'nested Make reused the rootless daemon and honored docker_socket=n\n'

cat > "$project/writer.sh" <<'GUEST'
set -eu
project=$1 image=$2 downloads=$3 source_socket=$4 daemon_id=$5
test "$(id -u)" = 0
test "$(cat "$project/input")" = private-input
if (printf changed >> "$downloads/readonly") 2>/dev/null; then exit 1; fi
docker run --rm --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --mount "type=bind,src=$project,dst=/work" --mount "type=bind,src=$source_socket,dst=/var/run/docker.sock" \
    --entrypoint /bin/sh "$image" -ec '
        test "$(docker info --format "{{.ID}}")" = "$1"
        test "$(cat /work/input)" = private-input
        printf child-owned-by-host-user > /work/result
    ' sh "$daemon_id"
GUEST
# The rootless installer selects a saved CLI context. Exercise that path
# independently of DOCKER_HOST, using only this test's Docker configuration.
export DOCKER_CONFIG="$temporary/client"
mkdir -m 700 "$DOCKER_CONFIG"
docker context create rootless --docker "host=$DOCKER_HOST" > /dev/null
unset DOCKER_HOST DOCKER_CONTEXT
docker context use rootless > /dev/null
printf -v writer_command 'sh %q %q %q %q %q %q' "$project/writer.sh" "$project" "$ROOTLESS_WORKBENCH_IMAGE" "$HOME/Downloads" "$socket_path" "$daemon_id"
make "${make_args[@]}" root=y "cmd=$writer_command"
test "$(cat "$project/result")" = child-owned-by-host-user
test "$(stat -c %u "$project/result")" = "$(id -u)"
test "$(cat "$HOME/Downloads/readonly")" = read-only
printf 'namespace-root writer, host UID ownership and read-only mount passed\n'
