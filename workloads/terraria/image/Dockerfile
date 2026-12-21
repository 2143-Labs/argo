# Official tModLoader dedicated-server image, vendored from tModLoader/tModLoader
# @ 8a57d4ab8bb4c85aaab1e0326a46396d309aafca,
# patches/tModLoader/Terraria/release_extras/DedicatedServerUtils/Dockerfile.
# Local changes are marked LOCAL: Alpine base raised off an end-of-life release,
# TMLVERSION pinned, management script pinned to the same commit, tmux + console
# wrapper so the console is scriptable and SIGTERM saves.
FROM ubuntu:22.04 as builder

# Update and install the libc requirement that Alpine does not support
ARG DEBIAN_FRONTEND=noninteractive
RUN dpkg --add-architecture i386 \
 && apt-get update -y \
 && apt-get install -y --no-install-recommends libc6:i386 \
 && rm -rf /var/lib/apt/lists/*

# LOCAL: upstream pins alpine:3.20, whose support ended 2026-04-01; 3.24 is supported to 2028-06.
FROM alpine:3.24

# TODO try to get gcompat working
RUN apk update \
    && apk add --no-cache bash curl nano file libgcc libstdc++ icu-libs \
    && rm -rf /var/cache/apk/*

# Copy the required libc files since gcompat does not work with steamcmd
COPY --from=builder \
    /lib/i386-linux-gnu/ld-linux.so.2 \
    /lib/i386-linux-gnu/libc.so.6 \
    /lib/i386-linux-gnu/libdl.so.2 \
    /lib/i386-linux-gnu/libm.so.6 \
    /lib/i386-linux-gnu/libpthread.so.0 \
    /lib/i386-linux-gnu/librt.so.1 \
    /lib/

ARG UID=1000
ARG GID=1000
ENV UMASK=0002

# LOCAL: pinned. Bump to the tModLoader release Steam's default (stable) branch ships.
ARG TMLVERSION=v2026.10.3.1

RUN addgroup -g $GID tml \
    && adduser -D --home /home/tml -u $UID -G tml tml

USER tml
ENV HOME /home/tml
ENV USER tml
ENV PATH="$PATH:$HOME/.bin"
WORKDIR $HOME

RUN mkdir -p ~/Steam ~/.bin \
    && curl -sqL "https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz" | tar zxvf - -C ~/Steam

# LOCAL: a committed file instead of upstream's heredoc. Podman/buildah keeps the heredoc's
# escaped \$@ literally, so `steamcmd +quit` got no arguments and waited at its prompt forever.
COPY --chown=tml:tml --chmod=0755 steamcmd.sh ./.bin/steamcmd

RUN steamcmd +quit

# LOCAL: pinned to the same commit instead of the moving 1.4.4 branch.
ADD --chown=tml:tml --chmod=0755 https://raw.githubusercontent.com/tModLoader/tModLoader/8a57d4ab8bb4c85aaab1e0326a46396d309aafca/patches/tModLoader/Terraria/release_extras/DedicatedServerUtils/manage-tModLoaderServer.sh .

RUN ISDOCKER=1 ./manage-tModLoaderServer.sh install-tml --github

# LOCAL: tmux holds the server console; `console <cmd>` types into it.
USER root
RUN apk add --no-cache tmux
COPY --chmod=0755 entrypoint.sh /usr/local/bin/tml-entrypoint
COPY --chmod=0755 console /usr/local/bin/console
USER tml
ENV TERM=xterm-256color

EXPOSE 7777

ENTRYPOINT [ "/usr/local/bin/tml-entrypoint" ]
