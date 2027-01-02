# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

ARG WORKLOAD_IMAGE=openshell-dev-sb-dev:local

# Core for the sandbox. The GUI runs on the host.
# releases.herdr.dev publishes no checksum file: hash of the downloaded asset.
FROM scratch AS release
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:c2779a183d8dae5183e08a3492b7fcb24e95d5da26386428365a884a9c02066d https://releases.herdr.dev/core/0.1.23/herdr-core-linux-x86_64.tar.gz /core.tar.gz

FROM ${WORKLOAD_IMAGE} AS unpack
LABEL openshell-dev-sb.build=true
RUN --mount=type=bind,from=release,source=/core.tar.gz,target=/tmp/core.tar.gz \
    mkdir /tmp/herdr-core \
    && tar -xzf /tmp/core.tar.gz -C /tmp/herdr-core herdr-core

FROM ${WORKLOAD_IMAGE}
# The install step copies this into ~/.local/bin, where `hc update` can replace it.
COPY --from=unpack --chown=0:0 --chmod=0555 /tmp/herdr-core/herdr-core /usr/local/lib/openshell-dev-sb/herdr-core
