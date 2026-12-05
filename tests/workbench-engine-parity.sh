#!/bin/bash
set -euo pipefail
project="$HOME/work/project with spaces"
cd "$project"

check_ssh_files() {
    test "${DOCKERFILES_SSH_FILES_DISABLED:-}" = 1
    test ! -e "$HOME/.ssh/parity-canary"
    test ! -e "$HOME/.host.ssh/parity-canary"
}

case "$1" in
    alias)
        image=$2 token=$3 label=$4
        agent="$HOME/.1password/agent.sock"
        test "$SSH_AGENT_ALIAS" = "$agent"
        SSH_AUTH_SOCK="$agent" ssh-add -T parent.pub
        child=$(docker create --pull=never --network none --label "$label" --user "$(id -u):$(id -g)" --entrypoint /bin/sh \
            -v "$agent:/agent:ro" --env SSH_AUTH_SOCK=/agent -v "$project:/project" "$image" -ec '
                ssh-add -T /project/child.pub
                printf "%s" "$1" > /project/alias-result
            ' sh "$token")
        printf '%s' "$child" > child-id
        docker start --attach "$child"
        exit 0
        ;;
    disabled)
        check_ssh_files
        test "${DOCKERFILES_SSH_AGENT_DISABLED:-}" = 1
        test -z "${SSH_AUTH_SOCK:-}${DOCKERFILES_DOCKER_SSH_SOCK:-}"
        test ! -S /var/run/docker.sock
        printf checked > disabled
        exit 23
        ;;
    child)
        check_ssh_files
        test ! -S /var/run/docker.sock
        test "$(id -u)" = "$2"
        test -S "$SSH_AUTH_SOCK"
        ssh-keygen -q -Y sign -f child.pub -n workbench-parity < child.challenge > child.sig
        printf '%s' "$3" > make-result
        exit 0
        ;;
esac

extra=$1 token=$2 daemon=$3 image=$4 owner=$5 tag=$6 uid=$7
check_ssh_files
test "$(id -u)" = "$uid"
test "$(docker info --format '{{.ID}}')" = "$daemon"
test "$(cat "$extra/input")" = "$token"
test "$(cat "$HOME/Downloads/input")" = "$token"
if (printf altered >> "$HOME/Downloads/input") 2>/dev/null; then exit 1; fi
ssh-keygen -q -Y sign -f parent.pub -n workbench-parity < parent.challenge > parent.sig

# This spelling lives in the parent. The Docker daemon must receive the host's
# physical work path and its own agent socket for either parent engine.
logical="/home/$USER/work/project with spaces"
child_user="$(id -u):$(id -g)"
docker run --rm --pull=never --network none --user "$child_user" --entrypoint /bin/sh \
    --mount "type=bind,src=$SSH_AUTH_SOCK,dst=/agent,readonly" --env SSH_AUTH_SOCK=/agent \
    --mount "type=bind,src=$extra,dst=/in,readonly" --mount "type=bind,src=$logical,dst=/out" "$image" -ec '
        ssh-add -T /out/child.pub
        test "$(cat /in/input)" = "$1"
        if (printf altered >> /in/input) 2>/dev/null; then exit 1; fi
        printf "%s" "$1" > /out/raw-result
    ' sh "$token"

cat > compose.yaml <<'COMPOSE'
services:
  verify:
    image: "${PARITY_IMAGE:?}"
    pull_policy: never
    network_mode: none
    user: "${PARITY_USER:?}"
    entrypoint: ["/bin/sh"]
    volumes:
      - type: bind
        source: .
        target: /out
        bind: {create_host_path: false}
COMPOSE
PARITY_IMAGE="$image" PARITY_USER="$child_user" docker compose -p "parity$token" -f "$logical/compose.yaml" \
    run --rm --no-deps -T verify -ec 'test -s /out/raw-result; printf "%s" "$1" > /out/compose-result' sh "$token"

# The nested checkout inherits the parent's selected agent and file-sharing policy.
make -C "$HOME/git/fixture" test engine=docker auto_install=n target=workbench \
    "creater=$owner" "tag=$tag" "work_dir=$project" docker_socket=n \
    "cmd=bash '$project/probe.sh' child '$uid' '$token'"
