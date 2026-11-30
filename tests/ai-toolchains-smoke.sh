#!/bin/bash
# Runs as the real Claude or Codex guest with no package registry access.
set -euo pipefail
test "$(id -u)" != 0
export CARGO_NET_OFFLINE=true GOPROXY=off GOTOOLCHAIN=local
project=$(mktemp -d)
trap 'rm -rf -- "$project"' EXIT
cd "$project"
cat > main.go <<'GO'
package main
import "fmt"
func main() { fmt.Println("go guest") }
GO
go build -o go-guest main.go
test "$(./go-guest)" = 'go guest'

cargo new --quiet --name ai_guest_tool --bin crate
cargo install --quiet --offline --path crate
test "$(command -v ai_guest_tool)" = "$HOME/.cargo/bin/ai_guest_tool"
test "$(ai_guest_tool)" = 'Hello, world!'
rustup show active-toolchain
rustc --version
test ! -w /opt/workbench-tools/rustup
bash -lc 'command -v cargo && go version && rustc --version'
