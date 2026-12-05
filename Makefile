# Export values instead of interpolating them into shell code (spaces are safe).
.DEFAULT_GOAL := all
PYTHON ?= python3
engine ?= auto
auto_install ?= y
export DF_REPO := $(CURDIR)
# `value` avoids Make interpreting dollar expressions intended for the guest
# shell (or literal dollar characters in paths and AI command arguments).
export DF_ENGINE = $(value engine)
export DF_AUTO_INSTALL = $(value auto_install)
export DF_TARGET = $(value target)
export DF_TAG = $(value tag)
export DF_MOUNT = $(value mount)
export DF_ROOT = $(value root)
export DF_AUTORM = $(value autorm)
export DF_CREATER = $(if $(value creater),$(value creater),$(value builder))
export DF_PORT = $(value port)
export DF_CNAME = $(value cname)
export DF_DAEMON = $(value daemon)
export DF_CMD = $(value cmd)
export DF_AUTOREBUILD = $(value autorebuild)
export DF_NOCACHE = $(value nocache)
export DF_WORK_DIR = $(if $(value work_dir),$(value work_dir),$(value workdir))
export DF_LOCALIMG = $(value localimg)
export DF_APPLE_ROOTFS = $(value apple_rootfs)
export DF_APPLE_AI_CACHE = $(value apple_ai_cache)
export DF_ARGS = $(value ARGS)
export DF_AI_BUILD = $(value ai_build)
export DF_CODEX_CMD = $(value CODEX_CMD)
export DF_CLAUDE_CMD = $(value CLAUDE_CMD)
export DF_SSH_AGENT = $(value ssh_agent)
export DF_SSH_FILES = $(value ssh_files)
export DF_GPG_FILES = $(value gpg_files)
export DF_DOCKER_BACKEND = $(value docker_backend)
export DF_DOCKER_SOCKET = $(value docker_socket)
export DF_NATIVE_IMAGES = $(value native_images)
export DF_NATIVE_WRITABLE = $(value native_writable)
export DF_NATIVE_MEMORY = $(value native_memory)
export DF_NATIVE_PROJECT = $(value native_project)
export DF_DOCKER_SSH_AGENT = $(value docker_ssh_agent)
export CONTAINER_MEMORY
export CONTAINER_BUILD_MEMORY
export APPLE_WORKBENCH_IMAGE ?= hinoshiba/workbench:latest
export APPLE_AI_IMAGE
export DOCKER_AI_IMAGE
export APPLE_MASK_IMAGE ?= alpine:3.22
export DOCKER_CHILD_IMAGE ?= alpine:3.20
export DOCKER_WORKBENCH_IMAGE

.PHONY: all build pull start test install uninstall attach stop clean allclean allrm allrmi allrmo check_health check_target help check check-apple repopull are_you_sure

.PHONY: check-mac-security
check-mac-security:
	@$(PYTHON) -I scripts/check_mac_security.py

.PHONY: native-workbench
native-workbench: export DF_TARGET = workbench
all build pull start test install uninstall attach stop clean allrm allrmi allrmo check_health check_target native-workbench:
	@$(PYTHON) scripts/launch.py $@

allclean: are_you_sure
	@$(PYTHON) scripts/launch.py allclean

# The former Docker system-prune command prompted before deleting volumes.
allrmo: are_you_sure

are_you_sure:
	@printf 'Are you sure? [y/N]: '; read -r answer && test "$$answer" = y

repopull:
	git pull

check:
	$(PYTHON) -m unittest discover -s tests -p 'test_*.py' -v
	@set -e; for script in dockerfiles/shared/*.sh dockerfiles/workbench/exec_user.sh dockerfiles/workbench/scripts/*.sh dockerfiles/claude-codex/*.sh tests/*.sh; do bash -n "$$script"; done

# Engine-specific parents execute exactly the same nested-Docker assertions.
.PHONY: check-workbench-docker check-workbench-apple
check-workbench-docker:
	$(PYTHON) tests/workbench_engine_parity.py --engine docker --image "$${DOCKER_WORKBENCH_IMAGE:-hinoshiba/workbench:latest}"
	$(PYTHON) tests/workbench-command-smoke.py --engine docker --image "$${DOCKER_WORKBENCH_IMAGE:-hinoshiba/workbench:latest}"

check-workbench-apple:
	$(PYTHON) tests/workbench_engine_parity.py --engine apple --image "$$APPLE_WORKBENCH_IMAGE" --docker-image "$${DOCKER_WORKBENCH_IMAGE:-$$APPLE_WORKBENCH_IMAGE}"
	$(PYTHON) tests/workbench-command-smoke.py --engine apple --image "$$APPLE_WORKBENCH_IMAGE"

check-apple:
	$(PYTHON) tests/workbench-screen-smoke.py --image "$$APPLE_WORKBENCH_IMAGE"
	$(PYTHON) tests/native-workbench-smoke.py --image "$$APPLE_WORKBENCH_IMAGE" --child-image "$$APPLE_MASK_IMAGE"
	$(PYTHON) tests/apple_runtime_smoke.py --image "$$APPLE_WORKBENCH_IMAGE" --child-image "$$DOCKER_CHILD_IMAGE" --docker-image "$$DOCKER_WORKBENCH_IMAGE"
	$(PYTHON) tests/ai-mask-smoke.py apple "$$APPLE_MASK_IMAGE"
	$(PYTHON) tests/ai-mask-smoke.py docker "$$DOCKER_CHILD_IMAGE"

help:
	@printf '%s\n' \
	  'make [all|start|build|pull|attach|stop|test|clean] target=<image>' \
	  '  engine=auto|apple|docker   auto: Apple silicon/macOS 26+, otherwise Docker' \
	  '  auto_install=n           Disable automatic installation of missing engines' \
	  '  apple_rootfs=n|auto|y     Prepared Apple root volume (auto for official Workbench and latest Claude/Codex)' \
	  '  make target=workbench engine=apple creater=hinoshiba apple_rootfs=y' \
	  '  localimg=y tag=<tag> creater=<name> cname=<name> cmd="command args"' \
	  '  root=y daemon=n autorm=n mount=<path> work_dir=<path> port=<port>' \
	  '  ssh_agent=<socket|n> docker_socket=<socket|n> ARGS="AI arguments"' \
	  '  docker_backend=auto|docker   Select routing for workbench Docker commands' \
	  'make native-workbench native_images="alpine:3.22" [native_project=/path] (Apple)' \
	  '  gpg_files=n             Omit automatic Workbench GnuPG and registry credential file shares' \
	  '  ssh_files=n             Omit host SSH files while retaining agent forwarding' \
	  '  docker_ssh_agent=<path>   SSH agent source visible to nested Docker daemon' \
	  'make check-apple           Run live Apple and nested Docker checks using local images' \
	  'make check-workbench-docker / check-workbench-apple   Check nested Docker, SSH and file sharing' \
	  'make check-mac-security    Check local Mac component versions against selected advisories' \
	  'make install / check / help; see docs/options.md and docs/container-runtimes.md'
