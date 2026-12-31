# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
ARG WORKLOAD_IMAGE=openshell-dev-sb-dev:local
ARG TARGETARCH

FROM scratch AS release-amd64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:fa7dac81fc43fe23a0fca9aff1dfbbd3aee1c34de8081a5c3055246153ced0d2 https://github.com/pingdotgg/t3code/releases/download/v0.1.14/t3-0.1.14-linux-x64.tar.gz /t3-0.1.14.tar.gz

FROM scratch AS release-arm64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:33044030a98677fd09fc47eb2ad01eea166c53416be25fe46269c97fe27c82af https://github.com/pingdotgg/t3code/releases/download/v0.1.14/t3-0.1.14-linux-arm64.tar.gz /t3-0.1.14.tar.gz

FROM release-${TARGETARCH} AS release

FROM ${WORKLOAD_IMAGE}
COPY --chown=0:0 --chmod=0555 install /usr/local/lib/openshell-dev-sb/t3/install
COPY --from=release / /usr/local/lib/openshell-dev-sb/t3/
