ARG strict
FROM ubuntu:${strict} AS ubuntu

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

FROM ubuntu
LABEL maintainer="s.k.noe@hinoshiba.com"

ENV SHELL /bin/bash
ENV DEBIAN_FRONTEND=noninteractive
ENV LANG ja_JP.UTF-8
ENV LC_ALL ja_JP.UTF-8

RUN --mount=type=bind,from=apt-mirrors,source=/build-apt,target=/run/build-apt \
    --mount=type=bind,from=apt-mirrors,source=/build-apt/ubuntu.sources,target=/etc/apt/sources.list.d/ubuntu.sources \
    apt-get -o APT::Update::Error-Mode=any update && \
    apt-get install -y whois dnsutils curl iputils-ping iputils-* wget \
                       less vim-nox grep netbase openssl && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

RUN mkdir /tmphome && \
    chmod 777 /tmphome
WORKDIR /tmphome
