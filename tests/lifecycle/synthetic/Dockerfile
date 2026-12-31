# Minimal workload for tests/lifecycle/run-light.sh: no toolchains, module layers or keyring.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
RUN apt-get -o Acquire::Retries=5 update --error-on=any \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 \
        install -y --no-install-recommends ca-certificates curl python3 \
    && rm -rf /var/lib/apt/lists/*
# Probe binary-scoped npm grants with curl at the Node path and at a path without a grant.
RUN install -D -m 0755 /usr/bin/curl /usr/local/lib/openshell-dev-sb/node/bin/node \
    && install -m 0755 /usr/bin/curl /usr/local/bin/ungranted
RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid sandbox --home-dir /sandbox --shell /bin/sh sandbox \
    && install -d -o sandbox -g sandbox /sandbox
ENV HOME=/sandbox
WORKDIR /sandbox
USER 10001:10001
