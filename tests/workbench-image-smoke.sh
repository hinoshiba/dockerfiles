#!/bin/bash
# Run inside the built image, for example:
# docker run --rm -i --entrypoint /bin/bash IMAGE -s < tests/workbench-image-smoke.sh
# container run --rm -i --entrypoint /bin/bash IMAGE -s < tests/workbench-image-smoke.sh
set -euo pipefail

export PATH="${HOME}/.cargo/bin:/usr/local/go/bin:${PATH}"

# Everyday tools, networking, source control, language tools and workbench helpers.
for command in bash sudo git git-lfs vim screen telnet nc nmap ifconfig tcpdump \
    curl wget less make hexdump ip zip gpg objdump jq ping dig rsync nkf \
    python3 pip3 flake8 pylint mypy black isort ruff numpydoc pytest \
    node npm npx n corepack gcc g++ devcontainer docker go rustup cargo rustc rustfmt \
    rust-analyzer work template work-git work-cve-maker dockerfiles; do
    command -v "$command" >/dev/null || { echo "Missing command: $command" >&2; exit 1; }
done

# Installed language libraries/docs remain; duplicated downloads and source builds do not.
test -d /usr/local/go/src
test -d /usr/local/include/node
test ! -e /tmp/workbench-python
test -z "$(find / -maxdepth 1 -name 'Python-*' -print -quit)"
test ! -d /usr/local/n/versions/node || test -z "$(find /usr/local/n/versions/node -mindepth 1 -print -quit)"
test ! -d /root/.cache/pip || test -z "$(find /root/.cache/pip -type f -print -quit)"
test ! -d /root/.npm || test -z "$(find /root/.npm -type f -print -quit)"

docker --version
docker compose version
git --version
git lfs version
vim --version | sed -n '1,3p'
screen --version
python3 --version
python3 - <<'PY'
import bz2
import ctypes
import curses
import dbm.gnu
import hashlib
import lzma
import readline
import sqlite3
import ssl
import zlib
from importlib.metadata import version

for package in (
    "pip", "flake8", "pylint", "mypy", "black", "isort", "xyzservices", "ruff",
    "numpydoc", "pytest", "pytest-benchmark",
):
    print(f"{package}: {version(package)}")
for codec in (bz2, lzma):
    assert codec.decompress(codec.compress(b"workbench")) == b"workbench"
with sqlite3.connect(":memory:") as db:
    assert db.execute("SELECT 308").fetchone() == (308,)
assert zlib.decompress(zlib.compress(b"workbench")) == b"workbench"
assert ssl.create_default_context().cert_store_stats()["x509_ca"] > 0
PY
node --version
node -e 'if (JSON.parse("{\"ok\":true}").ok !== true) process.exit(1)'
npm --version
n --version
devcontainer --version
go version
rustc --version
cargo --version
cargo clippy --version
rustfmt --version
rust-analyzer --version
rustup component list --installed | grep '^rust-src'
rustup component list --installed | grep '^rust-docs'

locale -a | grep -iq '^ja_JP\.utf8$'
test -f /etc/dotfiles/bashrc
test -f /etc/dotfiles/screenrc
test -d /var/dotfiles/.vim
echo 'Workbench image smoke checks passed.'

# Exercise the same installed templates and version pins that generated projects use.
(
    generated=$(mktemp -d)
    trap 'rm -rf "$generated"' EXIT
    for language in go rust node python; do
        case "$language" in
            go) expected=$(go env GOVERSION); expected=${expected#go} ;;
            rust) expected=$(rustc --version | awk '{print $2}') ;;
            node) expected=$(node -p 'process.versions.node') ;;
            python) expected=$(python3 -c 'import platform; print(platform.python_version())') ;;
        esac
        mkdir "$generated/$language"
        cd "$generated/$language"
        template "$language"
        grep -qxF "VERSION ?= $expected" Makefile
        make help >/dev/null
    done
)

# Exercise the actual user, sudo and root shells without a daemon mount.
export LOCAL_WHOAMI=socket_fixture LOCAL_UID=1778 LOCAL_GID=1778 DOCKER_SOCKET_DISABLED=1 DOCKERFILES_GPG_FILES_DISABLED=1
/usr/local/bin/exec_user.sh bash -ec '
    test "$(id -u)" = 1778
    test "$DOCKER_SOCKET_DISABLED" = 1
    test "$(sudo -n printenv DOCKER_SOCKET_DISABLED)" = 1
    test "$DOCKERFILES_GPG_FILES_DISABLED" = 1
    test "$(sudo -n printenv DOCKERFILES_GPG_FILES_DISABLED)" = 1
    test ! -S /var/run/docker.sock
'
WORKBENCH_ROOT=1 /usr/local/bin/exec_user.sh bash -ec '
    test "$(id -u)" = 0
    test "$DOCKERFILES_GPG_FILES_DISABLED" = 1
    test "$DOCKER_SOCKET_DISABLED" = 1
    test ! -S /var/run/docker.sock
'
