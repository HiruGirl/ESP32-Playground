FROM debian:12-slim

# Build dependencies for QEMU + ESP32 toolchain
# NOTE: This Dockerfile is marked UNTESTED — could not run docker build in sandbox.
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    clang \
    cmake \
    curl \
    git \
    libglib2.0-dev \
    libpixman-1-dev \
    libsdl2-dev \
    libgtk-3-dev \
    libvncserver-dev \
    libnfs-dev \
    libiscsi-dev \
    libcurl4-gnutls-dev \
    librbd-dev \
    libglusterfs-dev \
    libssh-dev \
    libcapstone-dev \
    libseccomp-dev \
    libspice-server-dev \
    libudev-dev \
    libfdt-dev \
    libpmem-dev \
    libvirglrenderer-dev \
    libxkbcommon-dev \
    python3 \
    python3-pip \
    ninja-build \
    meson \
    pkg-config \
    flex \
    bison \
    libelf-dev \
    zlib1g-dev \
    libssl-dev \
    liblzo2-dev \
    libsnappy-dev \
    libbz2-dev \
    libgcrypt20-dev \
    libgnutls28-dev \
    libnettle-dev \
    libgpg-error-dev \
    libgcrypt20-dev \
    libtasn1-6-dev \
    libp11-kit-dev \
    libidn2-dev \
    libunistring-dev \
    libffi-dev \
    libsqlite3-dev \
    libxml2-dev \
    libvdeplug-dev \
    libvdeplug-dev \
    libbluetooth-dev \
    libbrlapi-dev \
    libsasl2-dev \
    libxen-dev \
    libxml2-utils \
    gettext \
    && rm -rf /var/lib/apt/lists/*

# Xtensa ESP32 toolchain
ENV XTENSA_TOOLCHAIN_URL=https://github.com/espressif/crosstool-NG/releases/download/esp-2021r2/xtensa-esp32-elf-gcc8_4_0-esp-2021r2-linux-amd64.tar.gz
ENV XTENSA_TOOLCHAIN_DIR=/opt/xtensa-esp32-elf

RUN curl -sSL "$XTENSA_TOOLCHAIN_URL" | tar -xz -C /opt && \
    mv /opt/xtensa-esp32-elf/* /opt/ && \
    rmdir /opt/xtensa-esp32-elf

ENV PATH="$XTENSA_TOOLCHAIN_DIR/bin:$PATH"

# Copy build script
COPY scripts/build-qemu.sh /scripts/build-qemu.sh
RUN chmod +x /scripts/build-qemu.sh

WORKDIR /work

# Default command: show help
CMD ["/scripts/build-qemu.sh", "--help"]
