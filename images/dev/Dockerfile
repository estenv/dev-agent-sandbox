# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

ARG TARGETARCH

# uv's own installer and archive, installed user-owned at creation (install-uv).
FROM scratch AS uv-release-amd64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:6a1d7a83617dc91eaf8a991bc49a9995582d729805fb49eccc4706e9066c0f4d https://github.com/astral-sh/uv/releases/download/0.13.13/uv-installer.sh /uv-installer.sh
ADD --chmod=0444 --checksum=sha256:f5721ccf97321af0b405ca7d615a830a332848e3dfb293bcd93e95c829ab37a9 https://github.com/astral-sh/uv/releases/download/0.13.13/uv-x86_64-unknown-linux-gnu.tar.gz /uv-x86_64-unknown-linux-gnu.tar.gz

FROM scratch AS uv-release-arm64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:6a1d7a83617dc91eaf8a991bc49a9995582d729805fb49eccc4706e9066c0f4d https://github.com/astral-sh/uv/releases/download/0.13.13/uv-installer.sh /uv-installer.sh
ADD --chmod=0444 --checksum=sha256:0fde2c32458c8679c6abfd391a99a3c313527d777859ac2331aa9882bff0aa9e https://github.com/astral-sh/uv/releases/download/0.13.13/uv-aarch64-unknown-linux-gnu.tar.gz /uv-aarch64-unknown-linux-gnu.tar.gz

FROM uv-release-${TARGETARCH} AS uv-release

FROM scratch AS lazygit-release-amd64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:0347b058ceccd067f412e6db1a40217a4161fca53663183ffe34d0ac429a3f87 https://github.com/jesseduffield/lazygit/releases/download/v0.67.0/lazygit_0.67.0_linux_x86_64.tar.gz /lazygit.tar.gz

FROM scratch AS lazygit-release-arm64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:9d526b51c288110f5bf5d799075ba877705d350ca19537d2b8d8a7c8e5c2b1db https://github.com/jesseduffield/lazygit/releases/download/v0.67.0/lazygit_0.67.0_linux_arm64.tar.gz /lazygit.tar.gz

FROM lazygit-release-${TARGETARCH} AS lazygit-release

# Ubuntu 24.04 OCI index for linux/amd64 and linux/arm64.
FROM docker.io/library/ubuntu:noble-20261110.1@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b
LABEL openshell-dev-sb.build=true

# Install current Ubuntu packages, including security fixes, from the image's default
# archive sources. apt verifies every index and package against the bundled keyring.
# The stand-in package keeps gnome-keyring from installing GTK and systemd.
RUN --mount=type=bind,source=images/dev/keyring-headless.control,target=/tmp/keyring-headless.control \
    install -D -m 0644 /tmp/keyring-headless.control /tmp/keyring-headless/DEBIAN/control \
    && dpkg-deb --build /tmp/keyring-headless /tmp/keyring-headless.deb \
    && apt-get -o Acquire::Retries=5 update --error-on=any \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 upgrade -y \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 \
        install -y --no-install-recommends \
        bat build-essential ca-certificates curl dbus-daemon fd-find file fzf \
        git gnome-keyring htop jq less libglib2.0-bin libgssapi-krb5-2 \
        libicu74 libsecret-tools libssl3t64 libstdc++6 nano openssh-client \
        patch ripgrep tmux tree tzdata unzip vim xz-utils zlib1g zoxide zsh \
        /tmp/keyring-headless.deb \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd \
    && ln -sf /usr/bin/batcat /usr/local/bin/bat \
    && rm -rf /var/lib/apt/lists/* /tmp/keyring-headless /tmp/keyring-headless.deb

ARG TARGETARCH
RUN --mount=type=bind,source=images/dev/install-toolchains.sh,target=/tmp/install-toolchains.sh \
    --mount=type=bind,from=uv-release,source=/,target=/tmp/uv-release \
    --mount=type=bind,from=lazygit-release,source=/lazygit.tar.gz,target=/tmp/lazygit.tar.gz \
    /bin/sh /tmp/install-toolchains.sh "$TARGETARCH" \
    && tar -xzf /tmp/lazygit.tar.gz -C /usr/local/bin lazygit \
    && chown 0:0 /usr/local/bin/lazygit \
    && chmod 0555 /usr/local/bin/lazygit

# Ubuntu's make starts recipes with posix_spawn(POSIX_SPAWN_RESETIDS), and OpenShell's
# seccomp filter refuses every set*id call, so no recipe can run. Build the same version
# without posix_spawn: https://github.com/ai-openshell/openshell/issues/4102
# ftp.gnu.org is often slow or unreachable, so try mirrors first.
RUN mkdir /tmp/make \
    && cd /tmp/make \
    && for mirror in https://mirrors.kernel.org/gnu https://ftpmirror.gnu.org/gnu https://ftp.gnu.org/gnu; do \
        curl --fail --silent --show-error --location --connect-timeout 15 --speed-limit 10240 --speed-time 15 \
            --proto '=https' --proto-redir '=https' --output make.tar.gz "$mirror/make/make-4.3.tar.gz" \
        && echo 'e05fdde47c5f7ca45cb697e973894ff4f5d79e13b750ed57d7b66d8defc78e19  make.tar.gz' | sha256sum --check \
        && break; \
    done \
    && tar -xzf make.tar.gz --strip-components=1 \
    && ./configure --prefix=/usr --disable-posix-spawn --disable-dependency-tracking \
    && sh build.sh \
    && dpkg-divert --add --rename --divert /usr/bin/make.distrib /usr/bin/make \
    && install -s -m 0755 make /usr/bin/make \
    && rm -rf /tmp/make /usr/bin/make.distrib

COPY --chmod=0755 images/dev/keyring-service /usr/local/libexec/openshell-dev-sb-keyring
COPY --chmod=0444 images/dev/keyring-bus.conf /etc/openshell-dev-sb-keyring-bus.conf
# Shared by the T3 Code and Orca installers to install release archives.
COPY --chmod=0444 images/dev/install-release.bash /usr/local/libexec/openshell-dev-sb/install-release.bash
COPY --chmod=0755 images/dev/install-uv /usr/local/libexec/openshell-dev-sb/install-uv
COPY --chmod=0755 images/dev/install-dotnet /usr/local/libexec/openshell-dev-sb/install-dotnet
COPY --from=uv-release / /usr/local/lib/openshell-dev-sb/uv/

RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid sandbox --home-dir /sandbox --shell /bin/sh sandbox \
    && install -d -o sandbox -g sandbox /sandbox

ENV HOME=/sandbox \
    PATH="/sandbox/.local/bin:/sandbox/.cargo/bin:${PATH}:/sandbox/go/bin:/sandbox/.bun/bin:/sandbox/.dotnet/tools" \
    DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/openshell-dev-sb-keyring/bus \
    DOTNET_ROOT=/sandbox/.local/share/dotnet \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_GENERATE_ASPNET_CERTIFICATE=false \
    DOTNET_SYSTEM_NET_DISABLEIPV6=1 \
    VSTEST_ARTIFACTS_BASE_DIRECTORY=/sandbox/.cache/vstest-artifacts

WORKDIR /sandbox
USER 10001:10001
