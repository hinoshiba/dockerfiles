ARG strict
FROM python:${strict}
LABEL maintainer="s.k.noe@hinoshiba.com"

ENV LANG ja_JP.UTF-8
ENV DEBIAN_FRONTEND=noninteractive

RUN apt update && \
    apt install -y tzdata locales && \
    apt install -y build-essential gcc libssl-dev libffi-dev python3-dev && \
    apt clean && \
    rm -rf /var/lib/apt/lists/* && \
    ln -sf /usr/share/zoneinfo/Asia/Tokyo /etc/localtime && \
    locale-gen ja_JP.UTF-8

# Security cooldown: only adopt package releases older than this many days.
# Applied natively via pip's --uploaded-prior-to (ISO-8601 duration).
ARG COOLDOWN_DAYS=14
ENV COOLDOWN_DAYS=${COOLDOWN_DAYS}

ADD ./requirements.txt /tmp/requirements.txt

RUN printf '%s\n' 'pip==26.1.2 --hash=sha256:382ff9f685ee3bc25864f820aa50505825f10f5458ffff07e30a6d96e5715cab' | \
        python -m pip install --no-cache-dir --force-reinstall --only-binary=:all: --no-deps --require-hashes -r /dev/stdin && \
    python -m pip install --no-cache-dir --uploaded-prior-to "P${COOLDOWN_DAYS}D" -r /tmp/requirements.txt && \
    python -m pip install --no-cache-dir --uploaded-prior-to "P${COOLDOWN_DAYS}D" --force-reinstall --only-binary=:all: --no-deps pip

RUN mkdir /tmphome && \
    chmod 777 /tmphome
WORKDIR /tmphome
