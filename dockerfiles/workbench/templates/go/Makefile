BINS ?= $(notdir $(patsubst %/,%,$(wildcard cmd/*/)))
PKG_NAME ?=
OUTPUT_PATH ?= ./bin
BUILD_FLGS ?= -buildvcs=false -tags netgo -installsuffix netgo -ldflags='-extldflags="static"'
export BINS PKG_NAME BUILD_FLGS OUTPUT_PATH

.PHONY: all d-build d-mod d-modinit d-test d-clean build mod modinit test clean $(BINS)
all: d-test d-build

d-build:
	$(PROJECT_RUN) make build "BINS=$$BINS" "OUTPUT_PATH=$$OUTPUT_PATH" "BUILD_FLGS=$$BUILD_FLGS"

d-mod:
	$(PROJECT_RUN) make mod

d-modinit:
	$(PROJECT_RUN) make modinit "PKG_NAME=$$PKG_NAME"

d-test:
	$(PROJECT_RUN) make test

d-clean:
	$(PROJECT_RUN) make clean "OUTPUT_PATH=$$OUTPUT_PATH"

build: $(BINS)

$(BINS):
	go build $(BUILD_FLGS) -o "$(OUTPUT_PATH)/$@" "./cmd/$@"

mod:
	go mod tidy
	go mod vendor

modinit:
	go mod init "$$PKG_NAME"

test:
	go test -v -count=1 -timeout 30s ./...

clean:
	go clean
	@if test -d "$$OUTPUT_PATH"; then \
	    output=$$(cd -- "$$OUTPUT_PATH" && pwd -P) && root=$$(pwd -P) || exit 1; \
	    case "$$output" in "$$root"/*) rm -rf -- "$$output"/* ;; \
	        *) echo 'OUTPUT_PATH must be a subdirectory of the project' >&2; exit 2 ;; esac; \
	fi
