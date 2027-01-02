# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

ARG WORKLOAD_IMAGE=openshell-dev-sb-dev:local

# Sandbox server.
FROM scratch AS release
LABEL openshell-dev-sb.build=true
ADD --chmod=0555 --checksum=sha256:14d9e8bc8b4a9e0118d77c32266f76d461f09b40342eb23752960bd89f59929d https://github.com/herdrdev/herdr/releases/download/v0.9.5/herdr-linux-x86_64 /herdr

FROM ${WORKLOAD_IMAGE}
# The install step copies this into ~/.local/bin, where `herdr update` can replace it.
COPY --from=release --chown=0:0 /herdr /usr/local/lib/openshell-dev-sb/herdr
