#!/bin/sh
# Download one pinned tool and install it only if it is the file its publisher released.
# Usage: scripts/ci/install_tool.sh k3d|kubeconform|syft DIRECTORY
set -eu

tool="$1"
directory="$2"
os="$(uname -s | tr '[:upper:]' '[:lower:]')"
arch="$(uname -m)"
case "$arch" in x86_64) arch=amd64 ;; aarch64) arch=arm64 ;; esac

# The versions and, per platform, the SHA-256 each publisher gives in its release.
K3D=5.8.3
KUBECONFORM=0.8.0
SYFT=1.58.0
case "$tool-$os-$arch" in
    k3d-linux-amd64) sum=dbaa79a76ace7f4ca230a1ff41dc7d8a5036a8ad0309e9c54f9bf3836dbe853e ;;
    k3d-darwin-arm64) sum=8da468daa7dc7cf7cdd4735f90a9bb05179fa27858250f62e3d8cdf5b5ca0698 ;;
    kubeconform-linux-amd64) sum=9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883 ;;
    kubeconform-darwin-arm64) sum=f84f4dfbebf4a6b0b230385fa065a39ea35e02608c2b50d025dcf64775a69d67 ;;
    syft-linux-amd64) sum=8bf6b1b9f1cd0b9eaca595f8f4b45f5d2815850a5b0f78d31fac0023772d24e8 ;;
    *) echo "no pinned $tool for $os $arch" >&2; exit 2 ;;
esac
case "$tool" in
    k3d) url="https://github.com/k3d-io/k3d/releases/download/v$K3D/k3d-$os-$arch" ;;
    kubeconform) url="https://github.com/yannh/kubeconform/releases/download/v$KUBECONFORM/kubeconform-$os-$arch.tar.gz" ;;
    syft) url="https://github.com/anchore/syft/releases/download/v$SYFT/syft_${SYFT}_${os}_$arch.tar.gz" ;;
esac

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
curl -fsSL --retry 3 --max-time 300 -o "$work/download" "$url"
echo "$sum  $work/download" | sha256sum -c - >/dev/null || {
    echo "$url is not the released file: refused" >&2
    exit 1
}
mkdir -p "$directory"
case "$url" in
    *.tar.gz) tar -xzf "$work/download" -C "$work" "$tool" && install -m 0755 "$work/$tool" "$directory/$tool" ;;
    *) install -m 0755 "$work/download" "$directory/$tool" ;;
esac
