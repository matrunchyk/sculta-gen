# syntax=docker/dockerfile:1
# ---------- Stage 1: build the sculta CLI (CPU-only, Rust) ----------
FROM rust:1-slim AS sculta-builder
ARG SCULTA_REPO=https://github.com/wrong-nebula/sculta
# Sculta v0.5.1 (tag v0.5.1)
ARG SCULTA_REF=6b63c235f32a2a57ebeb0b914f04cd6b4e669208
RUN apt-get update && apt-get install -y --no-install-recommends git pkg-config ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git clone --filter=blob:none ${SCULTA_REPO} sculta \
    && cd sculta && git checkout ${SCULTA_REF} \
    && cargo build --release --locked -p sculta-cli \
    && cp target/release/sculta /usr/local/bin/sculta \
    && /usr/local/bin/sculta --version

# ---------- Stage 2: Python runtime ----------
FROM python:3.12-slim AS runtime
ARG TARGETARCH
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SCULTA_BIN=/usr/local/bin/sculta \
    SCULTA_GEN_JOBS_DIR=/data/jobs
# Headless Blender for the optional post-process and Cycles CPU studio renders:
# - amd64: official Blender 4.2.23 LTS tarball
# - arm64: Debian archive blender package (4.3.x on trixie)
ARG BLENDER_VERSION=4.2.23
ARG BLENDER_SERIES=4.2
RUN set -eux; \
    apt-get update; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in \
      amd64) \
        apt-get install -y --no-install-recommends fonts-dejavu-core curl xz-utils ca-certificates \
            libx11-6 libxi6 libxxf86vm1 libxfixes3 libxrender1 libgl1 libegl1 libsm6 libice6 libxkbcommon0 \
            libxkbcommon-x11-0 libgomp1 libdbus-1-3 libglib2.0-0t64; \
        curl -fsSL -o /tmp/blender.tar.xz \
            "https://download.blender.org/release/Blender${BLENDER_SERIES}/blender-${BLENDER_VERSION}-linux-x64.tar.xz"; \
        mkdir -p /opt/blender; \
        tar -xJf /tmp/blender.tar.xz -C /opt/blender --strip-components=1; \
        rm -f /tmp/blender.tar.xz; \
        rm -rf "/opt/blender/${BLENDER_SERIES}/datafiles/locale"; \
        ln -s /opt/blender/blender /usr/local/bin/blender; \
        apt-get purge -y curl xz-utils; \
        apt-get autoremove -y; \
        ;; \
      arm64) \
        apt-get install -y --no-install-recommends fonts-dejavu-core ca-certificates blender python3-numpy; \
        ;; \
      *) \
        echo "Unsupported TARGETARCH: $arch" >&2; \
        exit 1; \
        ;; \
    esac; \
    rm -rf /var/lib/apt/lists/*; \
    blender --background --version
COPY --from=sculta-builder /usr/local/bin/sculta /usr/local/bin/sculta
WORKDIR /app
COPY pyproject.toml README.md ./
COPY sculta_gen ./sculta_gen
RUN pip install . && sculta-gen --help >/dev/null && sculta --version
RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8000
WORKDIR /data
ENTRYPOINT ["sculta-gen"]
CMD ["--help"]
