#!/bin/bash
# Build titan_vcam.ko (MJPEG camera nodes for Android in Waydroid, docs/camera.md "Android")
# out of tree against the 6.12 build, in the build container:
#   container exec titan_build_ubuntu bash /workspace/modules/vcam/build612.sh
# Output: modules/vcam/out612/titan_vcam.ko
set -euo pipefail
# KDIR/KSRC, O and OUT612 may be set to build against another 6.12 tree (another stable release)
HERE=$(cd "$(dirname "$0")" && pwd)
KSRC=${KSRC:-/workspace/kernel_vol_mnt/mainline/linux-6.12.118}
SRC=/root/titan-vcam-612
rm -rf "$SRC"; mkdir -p "$SRC"
cp "$HERE/titan_vcam.c" "$HERE/Kbuild" "$SRC/"
# KBUILD_MODPOST_WARN: the build's Module.symvers may lack the media modules'
# symbols (as modules/venc/build612.sh); no MODVERSIONS, they resolve at load
make -C "$KSRC" O="${O:-/root/titan-6.12.118-build}" ARCH=arm64 M="$SRC" KBUILD_MODPOST_WARN=1 W=1 -j"$(nproc)" modules
mkdir -p "${OUT612:-$HERE/out612}"
cp "$SRC/titan_vcam.ko" "${OUT612:-$HERE/out612}/"
ls -l "${OUT612:-$HERE/out612}/titan_vcam.ko"
