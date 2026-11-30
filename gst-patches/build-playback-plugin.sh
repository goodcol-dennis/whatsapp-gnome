#!/bin/bash
# Build GStreamer's playback plugin (decodebin3 and friends) with the
# decodebin3 fix from this directory and install it where whatsapp.py picks it
# up: ~/.local/share/webkit-gst-plugins/ (slack and telegram load it too). Everything happens in user
# space; no package is touched. The plugin's basename wins over the system
# copy because whatsapp.py puts the directory first in GST_PLUGIN_PATH.
#
#   ./build-playback-plugin.sh            build, verify, install
#   ./build-playback-plugin.sh --verify   only run the reproduction against the
#                                         installed plugin
#
# Needs: gcc, pkg-config, python3-venv (meson and ninja come from pip),
# apt-get download access to the archive (the -dev headers of the installed
# GStreamer are extracted from the .debs, not installed), libglib2.0-dev,
# curl. Rebuild after a gst-plugins-base upgrade: the script refuses to
# install a plugin built from a version other than the one installed.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
FIXTURE="$HERE/../tests/narkina-e2e/fixtures/interleaved-av.mp4"
REPRO="$HERE/repro-interleave-deadlock.py"
WORK="${WORK:-${XDG_CACHE_HOME:-$HOME/.cache}/whatsapp-web/gst-build}"
# Shared by the whatsapp, slack and telegram wrappers.
DEST="${DEST:-${XDG_DATA_HOME:-$HOME/.local/share}/webkit-gst-plugins}"
ARCH=x86_64-linux-gnu
VER="$(gst-inspect-1.0 decodebin3 | awk '/^  Version/ {print $2}')"
[ -n "$VER" ] || { echo "cannot read the installed gst-plugins-base version" >&2; exit 1; }

# Runs the reproduction with and without a plugin directory. The fixture must
# fail without the fix (otherwise the test proves nothing) and pass with it.
verify() {
    local plugin_dir=$1 port pid reg rc
    reg="$(mktemp -d)"
    cd "$(dirname "$FIXTURE")"
    python3 -m http.server --bind 127.0.0.1 0 > "$reg/http.log" 2>&1 &
    pid=$!
    for _ in $(seq 1 20); do
        port="$(sed -n 's/.*port \([0-9]*\).*/\1/p' "$reg/http.log" | head -1)"
        [ -n "$port" ] && [ "$port" != 0 ] && break
        sleep 0.25
    done
    if [ -z "$port" ] || [ "$port" = 0 ]; then
        port=$(ss -ltnp 2>/dev/null | awk -v p="pid=$pid" '$0 ~ p {sub(/.*:/, "", $4); print $4; exit}')
    fi
    echo "verify: serving $(basename "$FIXTURE") on port $port"
    local url="http://127.0.0.1:$port/$(basename "$FIXTURE")"
    echo -n "  system plugin:  "
    GST_REGISTRY="$reg/system.bin" GST_PLUGIN_FEATURE_RANK=vah264dec:0 \
        /usr/bin/python3 "$REPRO" "$url" 6 || true
    echo -n "  patched plugin: "
    GST_REGISTRY="$reg/patched.bin" GST_PLUGIN_PATH="$plugin_dir" GST_PLUGIN_FEATURE_RANK=vah264dec:0 \
        /usr/bin/python3 "$REPRO" "$url" 6 && rc=0 || rc=$?
    kill "$pid" 2>/dev/null || true
    rm -rf "$reg"
    return $rc
}

if [ "${1:-}" = "--verify" ]; then
    verify "$DEST"
    exit $?
fi

mkdir -p "$WORK/debs" "$WORK/prefix/lib" "$WORK/prefix/pkgconfig" "$WORK/src"

echo "== headers of the installed GStreamer $VER (extracted, not installed)"
( cd "$WORK/debs" && apt-get download libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev )
for deb in "$WORK"/debs/*.deb; do dpkg -x "$deb" "$WORK/prefix"; done
# The -dev packages' unversioned .so symlinks dangle inside the prefix; link
# the system libraries instead and point the pkg-config files at them.
for lib in gstreamer gstbase gstcontroller gstnet; do
    ln -sf "/usr/lib/$ARCH/lib$lib-1.0.so.0" "$WORK/prefix/lib/lib$lib-1.0.so"
done
for pc in gstreamer-1.0 gstreamer-base-1.0 gstreamer-controller-1.0 gstreamer-net-1.0; do
    sed -e "s|^prefix=/usr|prefix=$WORK/prefix/usr|" \
        -e "s|^libdir=.*|libdir=$WORK/prefix/lib|" \
        -e "s|^toolsdir=.*|toolsdir=/usr/bin|" \
        -e "s|^pluginsdir=.*|pluginsdir=/usr/lib/$ARCH/gstreamer-1.0|" \
        "$WORK/prefix/usr/lib/$ARCH/pkgconfig/$pc.pc" > "$WORK/prefix/pkgconfig/$pc.pc"
done

echo "== meson + ninja in a venv"
[ -x "$WORK/venv/bin/meson" ] && [ -x "$WORK/venv/bin/ninja" ] \
    || { python3 -m venv "$WORK/venv" && "$WORK/venv/bin/pip" install -q meson ninja; }
# meson locates ninja through PATH (or $NINJA), not next to itself.
export PATH="$WORK/venv/bin:$PATH"

echo "== gst-plugins-base $VER source + patch"
SRC="$WORK/src/gst-plugins-base-$VER"
if [ ! -d "$SRC" ]; then
    ( cd "$WORK/src" && curl -fL -o "gst-plugins-base-$VER.tar.xz" \
        "https://gstreamer.freedesktop.org/src/gst-plugins-base/gst-plugins-base-$VER.tar.xz" \
        && tar xf "gst-plugins-base-$VER.tar.xz" )
fi
for PATCH in "$HERE"/*.patch; do
    if ! patch -d "$SRC" -p1 --forward --dry-run < "$PATCH" > /dev/null 2>&1; then
        # Already applied (dry run fails on reversed hunks) or does not apply.
        patch -d "$SRC" -p1 --forward --dry-run -R < "$PATCH" > /dev/null 2>&1 \
            || { echo "$(basename "$PATCH") does not apply to gst-plugins-base $VER" >&2; exit 1; }
        echo "   $(basename "$PATCH") already applied"
    else
        patch -d "$SRC" -p1 --forward < "$PATCH"
    fi
done

echo "== build (playback plugin only)"
BUILD="$WORK/build-$VER"
if [ ! -f "$BUILD/build.ninja" ]; then
    PKG_CONFIG_PATH="$WORK/prefix/pkgconfig" "$WORK/venv/bin/meson" setup "$BUILD" "$SRC" \
        -Dbuildtype=release -Dauto_features=disabled -Dplayback=enabled \
        -Dintrospection=disabled -Dtests=disabled -Dexamples=disabled -Ddoc=disabled \
        -Dnls=disabled -Dorc=disabled -Dtools=disabled -Dgl=disabled
fi
"$WORK/venv/bin/ninja" -C "$BUILD" gst/playback/libgstplayback.so
PLUGIN="$BUILD/gst/playback/libgstplayback.so"
ls -l "$PLUGIN"

echo "== verify against the fixture"
# Verify a staged copy, not the build tree: the plugin's RUNPATH starts with
# $ORIGIN/../../gst-libs/..., which in the build tree resolves to the tree's
# own libgstvideo/libgstaudio/libgstpbutils. Outside it those entries dangle
# and the system libraries are used, exactly as after installation.
STAGE="$WORK/stage"
rm -rf "$STAGE" && install -D -m 0644 "$PLUGIN" "$STAGE/libgstplayback.so"
verify "$STAGE"

echo "== install"
install -D -m 0644 "$STAGE/libgstplayback.so" "$DEST/libgstplayback.so"
echo "$VER" > "$DEST/VERSION"
echo "installed $DEST/libgstplayback.so (gst-plugins-base $VER). Restart WhatsApp."
