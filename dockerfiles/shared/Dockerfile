ARG strict
FROM ubuntu:${strict} AS ubuntu
ARG local_docker_gid
RUN (test -z "${local_docker_gid}" || groupadd -g "${local_docker_gid}" docker) && \
    groupadd --system workbench-tools

FROM ubuntu AS apt-mirrors
# Use Ubuntu's signed archive pockets during builds. Bind the derived sources
# only for the APT commands so the published image keeps its upstream settings.
RUN set -eu; dest=/build-apt; sources=/etc/apt/sources.list.d/ubuntu.sources; mkdir "$dest"; \
    if [ -f "$sources" ] && [ "$(dpkg --print-architecture)" = amd64 ]; then \
        for host in archive security; do \
            printf 'http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\nhttp://us-west-2.ec2.archive.ubuntu.com/ubuntu/\tpriority:2\nhttp://%s.ubuntu.com/ubuntu/\tpriority:3\n' "$host" > "$dest/$host.list"; \
        done; \
        sed -E 's#^URIs: http://(archive|security)\.ubuntu\.com/ubuntu/*$#URIs: mirror+file:/run/build-apt/\1.list#' "$sources" > "$dest/ubuntu.sources"; \
    elif [ -f "$sources" ] && [ "$(dpkg --print-architecture)" = arm64 ] && grep -Eq '^URIs: http://ports\.ubuntu\.com/ubuntu-ports/*$' "$sources"; then \
        printf 'http://azure.ports.ubuntu.com/ubuntu-ports/\tpriority:1\nhttp://ports.ubuntu.com/ubuntu-ports/\tpriority:2\nhttp://us.ports.ubuntu.com/ubuntu-ports/\tpriority:3\n' > "$dest/ports.list"; \
        sed -E 's#^URIs: http://ports\.ubuntu\.com/ubuntu-ports/*$#URIs: mirror+file:/run/build-apt/ports.list#' "$sources" > "$dest/ubuntu.sources"; \
    elif [ -f "$sources" ]; then cp "$sources" "$dest/ubuntu.sources"; \
    else touch "$dest/ubuntu.sources"; fi

FROM ubuntu AS downloads
RUN --mount=type=bind,from=apt-mirrors,source=/build-apt,target=/run/build-apt \
    --mount=type=bind,from=apt-mirrors,source=/build-apt/ubuntu.sources,target=/etc/apt/sources.list.d/ubuntu.sources \
    apt-get -o APT::Update::Error-Mode=any update && apt-get install -y --no-install-recommends ca-certificates curl jq libatomic1 xz-utils && rm -rf /var/lib/apt/lists/*

FROM downloads AS rust_builder
# rustup records concurrently installed components in completion order.
ARG RUST_VERSION
RUN test -n "${RUST_VERSION}" && \
    arch="$(uname -m)" && case "$arch" in \
        x86_64) checksum=b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55 ;; \
        aarch64) checksum=9f608c142e0e38a78957d0661ba1dfaf0b6fb37184cfaa4b9a0aa57af6184282 ;; \
        *) echo "Unsupported rustup architecture: $arch" >&2; exit 1 ;; \
    esac && \
    curl --proto '=https' --tlsv1.2 -fsSLo /tmp/rustup-init \
        "https://static.rust-lang.org/rustup/archive/1.29.3/$arch-unknown-linux-gnu/rustup-init" && \
    printf '%s  %s\n' "$checksum" /tmp/rustup-init | sha256sum -c - && chmod 755 /tmp/rustup-init && \
    /tmp/rustup-init -y --profile minimal --default-toolchain "${RUST_VERSION}" \
        --component clippy,rustfmt,rust-analyzer,rust-src,rust-docs && \
    manifest="$(/root/.cargo/bin/rustc --print sysroot)/lib/rustlib/components" && LC_ALL=C sort -o "$manifest" "$manifest" && \
    chgrp -R workbench-tools /root/.cargo /root/.rustup && chmod -R g+rwX /root/.cargo /root/.rustup && \
    mkdir -p /layer/opt/workbench-tools && \
    mv /root/.cargo /layer/opt/workbench-tools/cargo && mv /root/.rustup /layer/opt/workbench-tools/rustup && \
    find /layer -exec touch -h -d @0 '{}' +

FROM downloads AS go_builder
ARG GO_VERSION
RUN filename="go${GO_VERSION}.linux-$(dpkg --print-architecture).tar.gz" && \
    curl -fsSLo "$filename" "https://go.dev/dl/$filename" && \
    curl -fsSLo releases.json 'https://go.dev/dl/?mode=json&include=all' && \
    checksum="$(jq -er --arg file "$filename" '.[] | .files[] | select(.filename == $file) | .sha256' releases.json)" && \
    echo "$checksum  $filename" | sha256sum -c - && mkdir -p /layer/usr/local && \
    tar -xzf "$filename" -C /layer/usr/local && rm "$filename" releases.json && \
    touch -d @0 /layer /layer/usr /layer/usr/local

# Use the signed upstream archive on both architectures. The Ubuntu Node/npm
# packages are not needed to bootstrap these tools.
FROM downloads AS node_builder
ARG NODE_VERSION
ARG COOLDOWN_DAYS=14
RUN case "$(dpkg --print-architecture)" in amd64) arch=x64 ;; arm64) arch=arm64 ;; *) exit 1 ;; esac && \
    release="https://nodejs.org/dist/v${NODE_VERSION}" && archive="node-v${NODE_VERSION}-linux-$arch.tar.xz" && \
    curl -fsSLo /tmp/node-keys.kbx https://raw.githubusercontent.com/nodejs/release-keys/481637f813e912c4aa3622d7964ab426c97b8e8d/gpg/pubring.kbx && \
    curl -fsSLO "$release/SHASUMS256.txt" && curl -fsSLO "$release/SHASUMS256.txt.sig" && \
    gpgv --keyring /tmp/node-keys.kbx SHASUMS256.txt.sig SHASUMS256.txt && \
    curl -fsSLO "$release/$archive" && grep "  $archive\$" SHASUMS256.txt | sha256sum -c - && \
    tar -xJf "$archive" -C /usr/local --strip-components=1 --no-same-owner && \
    npm install -g --before="$(date -u -d "${COOLDOWN_DAYS} days ago" +%F)" n @devcontainers/cli corepack && \
    rm -rf "$archive" SHASUMS256.txt SHASUMS256.txt.sig /tmp/node-keys.kbx /root/.npm && \
    mkdir -p /layer/usr && mv /usr/local /layer/usr/ && find /layer -exec touch -h -d @0 '{}' +

# Preserve the full PGO build, including its static library and stdlib tests.
FROM ubuntu AS python_builder
ARG PYTHON_VERSION
ARG PYTHON_MAJOR
ARG COOLDOWN_DAYS=14
ENV SOURCE_DATE_EPOCH=0
RUN --mount=type=bind,from=apt-mirrors,source=/build-apt,target=/run/build-apt \
    --mount=type=bind,from=apt-mirrors,source=/build-apt/ubuntu.sources,target=/etc/apt/sources.list.d/ubuntu.sources \
    --mount=type=bind,source=shared/cpython-source.sha256,target=/run/cpython-source.sha256 \
    apt-get -o APT::Update::Error-Mode=any update && \
    apt-get install -y --no-install-recommends ca-certificates wget build-essential zlib1g-dev \
        libncurses5-dev libgdbm-dev libnss3-dev libssl-dev libreadline-dev libffi-dev \
        libbz2-dev liblzma-dev libsqlite3-dev && \
    mkdir /tmp/cpython && cd /tmp/cpython && \
    wget -q "https://www.python.org/ftp/python/${PYTHON_VERSION}/Python-${PYTHON_VERSION}.tgz" && \
    sha256sum "Python-${PYTHON_VERSION}.tgz" > actual.sha256 && \
    diff -u /run/cpython-source.sha256 actual.sha256 && \
    tar -xf "Python-${PYTHON_VERSION}.tgz" --strip-components=1 && \
    ./configure --enable-optimizations && make -j"$(nproc)" && make install COMPILEALL_OPTS="-j0 --hardlink-dupes" && \
    printf '%s\n' 'pip==26.1.2 --hash=sha256:382ff9f685ee3bc25864f820aa50505825f10f5458ffff07e30a6d96e5715cab' | \
        pip${PYTHON_MAJOR} install --no-cache-dir --force-reinstall --only-binary=:all: --no-deps --require-hashes -r /dev/stdin && \
    pip${PYTHON_MAJOR} install --no-cache-dir --uploaded-prior-to "P${COOLDOWN_DAYS}D" \
        --upgrade flake8 pylint mypy black isort xyzservices ruff numpydoc pytest pytest-benchmark && \
    pip${PYTHON_MAJOR} install --no-cache-dir --uploaded-prior-to "P${COOLDOWN_DAYS}D" --force-reinstall --only-binary=:all: --no-deps pip && \
    cd / && rm -rf /tmp/cpython /var/lib/apt/lists/* && \
    library="lib/python${PYTHON_MAJOR}" && mkdir -p /python-packages/usr/local/lib /layer/usr && \
    mv "/usr/local/$library" /python-packages/usr/local/lib/ && mkdir "/usr/local/$library" && \
    mv "/python-packages/usr/local/$library/lib-dynload" "/python-packages/usr/local/$library"/config-* "/usr/local/$library/" && \
    mv /usr/local /layer/usr/ && find /layer /python-packages -exec touch -h -d @0 '{}' +

FROM ubuntu AS common
LABEL maintainer="s.k.noe@hinoshiba.com"
ARG COOLDOWN_DAYS=14
ENV SHELL=/bin/bash \
    DEBIAN_FRONTEND=noninteractive \
    LANG=ja_JP.UTF-8 \
    LC_ALL=ja_JP.UTF-8 \
    COOLDOWN_DAYS=${COOLDOWN_DAYS}
RUN --mount=type=bind,from=apt-mirrors,source=/build-apt,target=/run/build-apt \
    --mount=type=bind,from=apt-mirrors,source=/build-apt/ubuntu.sources,target=/etc/apt/sources.list.d/ubuntu.sources \
    apt-get -o APT::Update::Error-Mode=any update && \
    apt-get install -y tzdata locales sudo git git-lfs curl wget less bash-completion make ca-certificates gnupg lsb-release \
        gcc g++ libc6-dev libncurses-dev libbz2-1.0 libffi8 libgdbm6t64 liblzma5 libreadline8t64 libsqlite3-0 libssl3t64 zlib1g && \
    install -d -m 0755 /etc/apt/keyrings && \
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && \
    docker_signer=9DC858229FC7DD38854AE2D88D81803C0EBFCD88 && \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc,$docker_signer] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" > /etc/apt/sources.list.d/docker.list && \
    apt-get -o APT::Update::Error-Mode=any update && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin && \
    rm -rf /var/lib/apt/lists/* && \
    ln -sf /usr/share/zoneinfo/Asia/Tokyo /etc/localtime && locale-gen ja_JP.UTF-8 && userdel -r ubuntu

RUN ln -s /opt/workbench-tools/cargo /root/.cargo && ln -s /opt/workbench-tools/rustup /root/.rustup
# Include parent directories in each layer. COPY would otherwise timestamp
# missing parents at build time and defeat registry deduplication across builds.
COPY --link --from=rust_builder /layer/ /
COPY --link --from=go_builder /layer/ /
COPY --link --from=python_builder /layer/ /
# Isolate stdlib/packages from PGO objects. The source path also distinguishes
# older COPY caches with identical file contents but separate cache inodes.
COPY --link --from=python_builder /python-packages/ /
COPY --link --from=node_builder /layer/ /
RUN python3 -c "import bz2, ctypes, curses, dbm.gnu, lzma, readline, sqlite3, ssl, zlib"

FROM common AS claude-codex
LABEL io.hinoshiba.apple-ai-package-prefetch="1" io.hinoshiba.apple-ai-plugin-prefetch="1" io.hinoshiba.apple-ai-direct-seeds="1"
RUN npm install -g @openai/codex --before="$(date -u -d "${COOLDOWN_DAYS} days ago" +%F)" && \
    rm -rf /root/.npm
COPY shared/guest-init.sh /usr/local/lib/dockerfiles/guest-init.sh
COPY claude-codex/seed-npm-package.cjs /usr/local/libexec/seed-npm-package.cjs
COPY --chmod=755 claude-codex/install-latest-ai.sh /usr/local/libexec/install-latest-ai
COPY claude-codex/install-current-ai.py /usr/local/libexec/install-current-ai.py
COPY --chmod=755 claude-codex/ai-on-demand.sh /usr/local/libexec/ai-on-demand
COPY claude-codex/ai-session.sh /usr/local/lib/dockerfiles/ai-session.sh
COPY claude-codex/exec_user.sh /usr/local/bin/exec_user.sh
COPY claude-codex/setup_cached_claude.py /usr/local/bin/setup_cached_claude.py
COPY claude-codex/setup_skills.sh /usr/local/bin/setup_skills.sh
COPY claude-codex/with-plugin-source.sh /usr/local/bin/with-plugin-source.sh
COPY claude-codex/setup_ecc.sh /usr/local/bin/setup_ecc.sh
RUN chmod +x /usr/local/bin/exec_user.sh /usr/local/bin/setup_skills.sh /usr/local/bin/setup_ecc.sh

# Version-controlled coding-knowhow skills (Agent Skills / SKILL.md format).
# Baked in as the read-only source of truth; setup_skills.sh links these into
# ~/.agents/skills, ~/.claude/skills and ~/.codex/skills at container start.
COPY claude-codex/skills /opt/coding-skills

COPY --chmod=0440 shared/docker-socket-policy /etc/sudoers.d/dockerfiles-docker-socket
ENTRYPOINT ["/usr/local/bin/exec_user.sh"]
CMD ["/bin/bash"]

FROM common AS workbench
ARG NODE_VERSION
ARG PYTHON_VERSION
RUN --mount=type=bind,from=apt-mirrors,source=/build-apt,target=/run/build-apt \
    --mount=type=bind,from=apt-mirrors,source=/build-apt/ubuntu.sources,target=/etc/apt/sources.list.d/ubuntu.sources \
    apt-get -o APT::Update::Error-Mode=any update && \
    apt-get install -y vim screen telnet netcat-openbsd nmap net-tools tcpdump bsdmainutils iproute2 \
        zip gnupg2 binutils jq iputils-ping dnsutils rsync nkf && \
    rm -rf /var/lib/apt/lists/* && update-alternatives --set editor /usr/bin/vim.basic
# Only Vim configuration and its cooldown policy affect the downloaded plugins.
COPY workbench/dotfiles/vimrc /etc/dotfiles/vimrc
COPY --chmod=755 workbench/scripts/vim-plugin-cooldown.sh /usr/local/bin/vim-plugin-cooldown
RUN mkdir /var/dotfiles && \
    vim -E -s -c "source /etc/dotfiles/vimrc | NeoBundleInstall | qa" && \
    /usr/local/bin/vim-plugin-cooldown && \
    mv ~/.vim /var/dotfiles/.vim && \
    chgrp -R workbench-tools /var/dotfiles/.vim && chmod -R g+rwX /var/dotfiles/.vim

COPY shared/guest-init.sh /usr/local/lib/dockerfiles/guest-init.sh
COPY --chmod=755 workbench/scripts/docker /usr/local/bin/docker
COPY workbench/scripts/native-docker.py /usr/local/lib/dockerfiles/native-docker.py
COPY workbench/dotfiles /etc/dotfiles
COPY workbench/templates /usr/local/src/templates
ARG GO_VERSION
ARG RUST_VERSION
RUN cd /usr/local/src/templates && test -s common.mk && mkdir -p rust node && \
    printf '%s\n' "${GO_VERSION}" > go/version && \
    printf '%s\n' "${RUST_VERSION}" > rust/version && \
    printf '%s\n' "${NODE_VERSION}" > node/version && \
    printf '%s\n' "${PYTHON_VERSION}" > python/version
COPY workbench/exec_user.sh /usr/local/bin/exec_user.sh
COPY workbench/scripts/clone.sh /usr/local/bin/clone.sh
COPY workbench/scripts/work.sh /usr/local/bin/work
COPY workbench/scripts/template.sh /usr/local/bin/template
COPY workbench/scripts/work-git.sh /usr/local/bin/work-git
COPY workbench/scripts/work-cve-maker.sh /usr/local/bin/work-cve-maker
COPY workbench/scripts/dockerfiles.sh /usr/local/bin/dockerfiles
COPY workbench/scripts/docker-with-make-config.sh /usr/local/bin/docker-with-make-config.sh
RUN chmod +x /usr/local/bin/exec_user.sh && \
    chmod +x /usr/local/bin/clone.sh && \
    chmod +x /usr/local/bin/work && \
    chmod +x /usr/local/bin/template && \
    chmod +x /usr/local/bin/work-git && \
    chmod +x /usr/local/bin/work-cve-maker && \
    chmod +x /usr/local/bin/dockerfiles && \
    chmod +x /usr/local/bin/docker-with-make-config.sh

COPY --chmod=0440 shared/docker-socket-policy /etc/sudoers.d/dockerfiles-docker-socket
ENTRYPOINT ["/usr/local/bin/exec_user.sh"]
