#!/bin/bash
set -eu

DOCKERFILE_PATH=${PATH_DOCKERFILES:-"${HOME}/git/github.com/hinoshiba/dockerfiles"}
cd "${DOCKERFILE_PATH}"
