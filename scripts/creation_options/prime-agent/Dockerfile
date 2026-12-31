# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
ARG WORKLOAD_IMAGE=openshell-dev-sb-dev:local
ARG TARGETARCH

FROM scratch AS release-amd64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:4d0ef734295b92b0929178862f549224ef8ad951f87f03fdae69a65ac893da56 https://github.com/PrimeIntellect-ai/prime-agent/releases/download/v0.10.8/prime-agent-0.10.8-linux-x64.tar.gz /prime-agent-0.10.8-linux-x64.tar.gz

FROM scratch AS release-arm64
LABEL openshell-dev-sb.build=true
ADD --chmod=0444 --checksum=sha256:e056bb9087de7bfcea778fce9aed29c527e9a3d9cfa917356aafa867fc6560c9 https://github.com/PrimeIntellect-ai/prime-agent/releases/download/v0.10.8/prime-agent-0.10.8-linux-arm64.tar.gz /prime-agent-0.10.8-linux-arm64.tar.gz

FROM release-${TARGETARCH} AS release

FROM ${WORKLOAD_IMAGE}
COPY --from=release / /usr/local/lib/openshell-dev-sb/prime-agent/
