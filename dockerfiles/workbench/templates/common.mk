# Included in the generated Makefile so the project can run outside workbench.
export PROJECT_IMAGE := $(TARGET):$(VERSION)
export PROJECT_OPTIONS = $(value OPT)
export PROJECT_SSH_FILES = $(value ssh_files)
export PROJECT_LANGUAGE := $(TEMPLATE_LANGUAGE)
COOLDOWN_DAYS ?= 14
export COOLDOWN_DAYS

define project_guest
uid=$1 gid=$2 user_setup=$3
shift 3
# OpenSSH resolves its home through passwd, even when HOME is already set.
if ! getent group "$gid" >/dev/null; then groupadd -g "$gid" "project-$gid"; fi
if entry=$(getent passwd "$uid"); then
    account=${entry%%:*}
    if [[ $(cut -d: -f6 <<<"$entry") != "$HOME" ]]; then usermod -d "$HOME" "$account"; fi
else
    account="project-$uid"
    useradd -M -u "$uid" -g "$gid" -d "$HOME" -s /bin/bash "$account"
fi
install -d -m 700 -o "$uid" -g "$gid" "$HOME"
export USER="$account" LOGNAME="$account"
as_project=(setpriv --reuid "$uid" --regid "$gid" --no-new-privs)
groups=(--clear-groups)
if [[ -n ${SSH_AUTH_SOCK:-} ]]; then
    if [[ ! -S $SSH_AUTH_SOCK ]]; then
        echo 'The configured SSH agent socket is missing.' >&2
        exit 1
    fi
    if ! "${as_project[@]}" --clear-groups test -w "$SSH_AUTH_SOCK"; then
        # Docker Desktop can require the owning group of its forwarded socket.
        socket_group=$(stat -c '%g' "$SSH_AUTH_SOCK")
        groups=(--groups "$socket_group")
        if ! "${as_project[@]}" "${groups[@]}" test -w "$SSH_AUTH_SOCK"; then
            echo 'The project user cannot write to the configured SSH agent socket.' >&2
            exit 1
        fi
    fi
fi
exec "${as_project[@]}" "${groups[@]}" /bin/bash -eu -c "$user_setup" -- "$@"
endef

define project_user
cd /src
export PATH="$HOME/.local/bin:$PATH"
case "$PROJECT_LANGUAGE" in
    go) export GOPATH="$HOME/go" ;;
    rust) export CARGO_HOME="$HOME/.cargo" ;;
    python)
        [[ $COOLDOWN_DAYS =~ ^[0-9]+$ ]] || { echo 'COOLDOWN_DAYS must be a number' >&2; exit 2; }
        # Preserve the base image's resolver when it already supports duration cutoffs.
        bootstrapped_pip=0
        if ! python -c 'import pip; exit(tuple(map(int, pip.__version__.split(".")[:2])) < (26, 1))'; then
            printf '%s\n' 'pip==26.1.2 --hash=sha256:382ff9f685ee3bc25864f820aa50505825f10f5458ffff07e30a6d96e5715cab' | \
                python -m pip install --user --quiet --force-reinstall --only-binary=:all: --no-deps --require-hashes -r /dev/stdin
            bootstrapped_pip=1
        fi
        python -m pip install --user --quiet --uploaded-prior-to "P${COOLDOWN_DAYS}D" pytest
        if [[ $bootstrapped_pip == 1 ]]; then
            python -m pip install --user --quiet --uploaded-prior-to "P${COOLDOWN_DAYS}D" --force-reinstall --only-binary=:all: --no-deps pip
        fi
        ;;
esac
exec "$@"
endef

define project_host
project=$(pwd -P)
uid=$(id -u) gid=$(id -g)
guest_home=/home/project
if [[ $uid == 0 ]]; then guest_home=/root; fi
bind() {
    case "$1" in *','*|*'"'*) echo "Docker bind source contains a comma or quote: $1" >&2; exit 2 ;; esac
    options+=(--mount "type=bind,src=$1,dst=$2${3:-}")
}
bind_provider_alias() {
    local alias_path=${SSH_AGENT_ALIAS:-${SSH_AUTH_SOCK:-}} guest_alias
    case "$alias_path" in
        "$HOME/.1password/agent.sock"|"$HOME/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock") ;;
        *) return 0 ;;
    esac
    [[ -z ${DOCKER_HOST:-}${DOCKER_CONTEXT:-}${DOCKER_CONFIG:-}${DOCKER_TLS:-}${DOCKER_TLS_VERIFY:-}${DOCKER_CERT_PATH:-}${DOCKER_CUSTOM_HEADERS:-} ]] || return 0
    if [[ -n ${DOCKERFILES_GUEST_SSH_SOCK:-} ]]; then
        # An Apple guest's socket and Docker Desktop's agent are independent.
        [[ $agent == "${DOCKERFILES_DOCKER_SSH_ALIAS_SOURCE:-}" && -n ${SSH_AGENT_ALIAS:-} ]] || return 0
    else
        [[ $agent != /run/host-services/ssh-auth.sock && -S $alias_path && $alias_path -ef $agent ]] || return 0
    fi
    [[ $(docker context show 2>/dev/null) == default ]] || return 0
    guest_alias="$guest_home/${alias_path#"$HOME/"}"
    bind "$agent" "$guest_alias" ,readonly
    # Keep absolute host paths out of the shared project and SSH mounts.
    [[ $HOME == "$(cd -P -- "$HOME" && pwd -P)" ]] || return 0
    case "$HOME/" in
        /src/*|"$guest_home/.ssh/"*|"$guest_home/.gitconfig/"*) return 0 ;;
    esac
    if [[ $alias_path != "$guest_alias" ]]; then bind "$agent" "$alias_path" ,readonly; fi
}
options=(run)
if [[ -n ${PROJECT_OPTIONS:-} ]]; then
    read -r -a extra <<<"$PROJECT_OPTIONS"
    options+=("${extra[@]}")
else
    options+=(--rm --interactive)
    if [[ -t 0 ]]; then options+=(--tty); fi
fi
bind "$project" /src
share_ssh_config=false
if [[ ${PROJECT_SSH_FILES:-} == n || ${DOCKERFILES_SSH_FILES_DISABLED:-} == 1 ]]; then
    options+=(--env DOCKERFILES_SSH_FILES_DISABLED=1)
elif [[ -d $HOME/.ssh ]]; then
    bind "$HOME/.ssh" "$guest_home/.ssh" ,readonly
    if [[ -f $HOME/.ssh/config ]]; then share_ssh_config=true; fi
fi
if [[ -f $HOME/.gitconfig ]]; then bind "$HOME/.gitconfig" "$guest_home/.gitconfig" ,readonly; fi
agent=${DOCKERFILES_DOCKER_SSH_SOCK:-}
if [[ ${DOCKERFILES_SSH_AGENT_DISABLED:-} != 1 ]]; then
    if [[ -z $agent && -n ${SSH_AUTH_SOCK:-} ]]; then
        if [[ $OSTYPE == darwin* ]]; then agent=/run/host-services/ssh-auth.sock; else agent=$SSH_AUTH_SOCK; fi
    fi
    if [[ -n $agent ]]; then
        bind "$agent" /run/project-ssh-agent.sock ,readonly
        options+=(--env SSH_AUTH_SOCK=/run/project-ssh-agent.sock)
        if [[ $share_ssh_config == true ]]; then bind_provider_alias; fi
    fi
fi
exec docker "${options[@]}" --env "HOME=$guest_home" --env PROJECT_LANGUAGE --env COOLDOWN_DAYS \
    --entrypoint /bin/bash "$PROJECT_IMAGE" -eu -c "$PROJECT_GUEST" -- "$uid" "$gid" "$PROJECT_USER" "$@"
endef

export PROJECT_GUEST := $(value project_guest)
export PROJECT_USER := $(value project_user)
export PROJECT_HOST := $(value project_host)
PROJECT_RUN = @bash -eu -c "$$PROJECT_HOST" --

.PHONY: help d-attach
help: ## help
	@awk -F ':|##' '/^[^\t].+?:.*?##/ {printf "\033[36m%-30s\033[0m %s\n", $$1, $$NF}' Makefile

d-attach: ## attach container
	$(PROJECT_RUN) /bin/bash

define project_offline
project=$(pwd -P)
case "$project" in *','*|*'"'*) echo "Docker bind source contains a comma or quote: $project" >&2; exit 2 ;; esac
scratch=/tmp
case "$PROJECT_LANGUAGE" in
    go)
        scratch=/tmp:exec
        set -- env GOPATH=/tmp/go GOCACHE=/tmp/go-cache GOPROXY=off GOTOOLCHAIN=local \
            go test -mod=vendor -p=1 -count=1 -timeout 30s ./...
        ;;
    rust)
        scratch=/tmp:exec
        set -- env CARGO_HOME=/tmp/cargo CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=1 \
            cargo test --offline --locked --target-dir /tmp/target
        ;;
    node) set -- node --test ;;
    python) set -- python -B -m unittest discover -s tests ;;
    *) echo "Unknown project language: $PROJECT_LANGUAGE" >&2; exit 2 ;;
esac
exec docker run --rm --pull=never --network none --read-only --cap-drop ALL \
    --label io.github.hinoshiba.native-tmpfs=private-test --tmpfs "$scratch" --user "$(id -u):$(id -g)" \
    --mount "type=bind,src=$project,dst=/workspace,readonly" -w /workspace -e HOME=/tmp "$PROJECT_IMAGE" /bin/setpriv --no-new-privs "$@"
endef
export PROJECT_OFFLINE := $(value project_offline)

.PHONY: d-test-offline
d-test-offline: ## test local sources and dependencies without network access
	@bash -eu -c "$$PROJECT_OFFLINE"
