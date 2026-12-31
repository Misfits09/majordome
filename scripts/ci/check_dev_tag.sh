#!/bin/sh
# A development build never takes a name that releases publish under: `latest`, a version
# (0.21.0, v1, 1.2.0-rc.1) or a chart's metadata tag.
set -eu

tag="$1"
refuse() {
    echo "::error::'$tag' cannot be used for a development image: $1" >&2
    exit 1
}
case "$tag" in
    "" | *[!A-Za-z0-9_.-]* | [.-]*) refuse "not an image tag" ;;
    latest | artifacthub.io) refuse "releases publish it" ;;
esac
if printf '%s\n' "$tag" | grep -Eq '^v?[0-9]+(\.[0-9]+){0,2}([-+].*)?$'; then
    refuse "version numbers belong to releases"
fi
echo "$tag"
