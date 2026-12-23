# Verified multi-architecture index: Linux amd64 and arm64.
FROM ubuntu:24.04@sha256:534baea6a22c03a63003dbc8dbe78fe34bc0d7e595d9a9dc9834884ff530eb55

LABEL org.opencontainers.image.title="OpenWrt R5S build tools"

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash binutils bison build-essential bzip2 ca-certificates clang file flex \
      g++ gawk gettext git jq libelf-dev libncurses-dev \
      libssl-dev libxml-parser-perl make openssh-client patch perl python3 python3-dev \
      python3-pyelftools python3-setuptools \
      proot qemu-user-static squashfs-tools rsync subversion swig time unzip wget xsltproc zlib1g-dev zstd \
 && if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      apt-get install -y --no-install-recommends gcc-multilib g++-multilib; \
    fi \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /usr/local/share/openwrt-builder \
 && dpkg-query -W > /usr/local/share/openwrt-builder/packages.txt

WORKDIR /work

COPY build_firmware.py settings.py /usr/local/lib/openwrt-builder/

ENTRYPOINT ["python3", "/usr/local/lib/openwrt-builder/build_firmware.py"]
