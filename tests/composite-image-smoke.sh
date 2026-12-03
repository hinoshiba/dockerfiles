#!/bin/bash
# Run inside workbench/claude-codex with EXPECTED_* from checkout version files.
set -euo pipefail
export PATH="${HOME}/.cargo/bin:/usr/local/go/bin:${PATH}"
test "$(rustc --version | awk '{print $2}')" = "${EXPECTED_RUST}"
test "$(go version | awk '{print $3}')" = "go${EXPECTED_GO}"
test "$(python3 --version | awk '{print $2}')" = "${EXPECTED_PYTHON}"
test "$(node --version)" = "v${EXPECTED_NODE}"

smoke_dir="$(mktemp -d)"
trap 'rm -rf "$smoke_dir"' EXIT
cd "$smoke_dir"
grep -Eq 'signed-by=/etc/apt/keyrings/docker\.asc,[A-F0-9]{40}\]' /etc/apt/sources.list.d/docker.list
printf 'fn main() { println!("rust-ok"); }\n' > main.rs
rustc main.rs -o rust-smoke
test "$(./rust-smoke)" = rust-ok
printf 'package main\nimport "fmt"\nfunc main() { fmt.Println("go-ok") }\n' > main.go
test "$(go run main.go)" = go-ok
cat > cgo.go <<'GO'
package main
// #include <stdlib.h>
import "C"
func main() { if C.abs(-3) != 3 { panic("cgo failed") } }
GO
CGO_ENABLED=1 go run cgo.go
printf 'int main() { return 0; }\n' | g++ -x c++ -o cpp-smoke -
./cpp-smoke
cat > embed.c <<'C'
#include <Python.h>
int main(void) {
    Py_Initialize();
    return Py_FinalizeEx() < 0;
}
C
gcc embed.c $(python3-config --embed --cflags --ldflags) -o embedded-python
./embedded-python
python3 - <<'PYTHON'
import bz2
import ctypes
import importlib.util
import lzma
import sqlite3
import ssl
import sysconfig
import test.support
import zlib
from importlib.metadata import version
from pathlib import Path

assert '--enable-optimizations' in sysconfig.get_config_var('CONFIG_ARGS')
assert (Path(sysconfig.get_config_var('LIBDIR')) / sysconfig.get_config_var('LIBRARY')).is_file()
aliases = str(Path(sysconfig.get_path('stdlib')) / 'encodings' / 'aliases.py')
default, optimized, no_docstrings = [
    Path(importlib.util.cache_from_source(aliases, optimization=level)) for level in ('', '1', '2')
]
assert default.samefile(optimized)
assert optimized.samefile(no_docstrings) == (optimized.read_bytes() == no_docstrings.read_bytes())
for package in (
    "pip", "flake8", "pylint", "mypy", "black", "isort",
    "xyzservices", "ruff", "numpydoc", "pytest", "pytest-benchmark",
):
    assert version(package)
for codec in (bz2, lzma, zlib):
    assert codec.decompress(codec.compress(b"ok")) == b"ok"
with sqlite3.connect(":memory:") as db:
    assert db.execute("select 42").fetchone() == (42,)
PYTHON
node -e 'if (JSON.parse("{\"ok\":true}").ok !== true) process.exit(1)'
npm --version
n --version
corepack --version
devcontainer --version
docker compose version
if [ -f /usr/local/bin/setup_skills.sh ]; then
    codex --version
fi
gcc --version | head -n 1
g++ --version | head -n 1
cargo clippy --version
rustfmt --version
rust-analyzer --version
rustup component list --installed | grep '^rust-src'
rustup component list --installed | grep '^rust-docs'
echo 'Checkout-pinned toolchains passed.'
