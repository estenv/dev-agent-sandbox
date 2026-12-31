ARG WORKLOAD_IMAGE=openshell-dev-sb-dev:local
FROM ${WORKLOAD_IMAGE}

# playwright-core 1.66.0 Chromium and Firefox nativeDeps for Ubuntu 24.04, excluding headed-only Xvfb.
USER root
RUN apt-get -o Acquire::Retries=5 update --error-on=any \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        fonts-freefont-ttf fonts-ipafont-gothic fonts-liberation fonts-noto-color-emoji \
        fonts-tlwg-loma-otf fonts-unifont fonts-wqy-zenhei libasound2t64 \
        libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libavcodec60 libcairo-gobject2 \
        libcairo2 libcups2t64 libdbus-1-3 libdrm2 libfontconfig1 libfreetype6 libgbm1 \
        libgdk-pixbuf-2.0-0 libglib2.0-0t64 libgtk-3-0t64 libnspr4 libnss3 libpango-1.0-0 \
        libpangocairo-1.0-0 libx11-6 libx11-xcb1 libxcb-shm0 libxcb1 libxcomposite1 \
        libxcursor1 libxdamage1 libxext6 libxfixes3 libxi6 libxkbcommon0 libxrandr2 \
        libxrender1 xfonts-cyrillic xfonts-scalable \
    && rm -rf /var/lib/apt/lists/*
# Loaded through NODE_OPTIONS (option.json).
COPY --chmod=0444 openshell-compat.js /usr/local/lib/openshell-dev-sb/openshell-compat.js
USER 10001:10001
