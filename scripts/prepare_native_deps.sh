#!/usr/bin/env bash
# Prepare bundled native dependencies for EasyTier Extension plugins:
#   - screen-share: FFmpeg (macOS x64/arm64 with VideoToolbox; Linux x64/arm64 with VA-API/NVENC/xcbgrab) + Linux X11 libs
#   - mouse-share: Linux X11 client libs (libX11, libXtst, libXi, libXfixes, libXrandr + X11 deps)
#   - clipboard-share: Linux wl-copy, wl-paste, xclip, xsel + X11/Wayland client libs
#
# Runs on ubuntu-22.04 (glibc 2.35) so bundled ELF binaries & libs work across modern Linux distros.
set -euo pipefail

OUT_DIR="${1:-native-deps}"
mkdir -p "$OUT_DIR"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "=== Installing packaging tools (patchelf, xz-utils, file) ==="
sudo apt-get update -qq
sudo apt-get install -y -qq patchelf xz-utils file curl ca-certificates >/dev/null

# ---------------- 1. ScreenShare FFmpeg (macOS & Linux) ----------------
echo "=== Downloading macOS static FFmpeg (VideoToolbox) ==="
mkdir -p "$OUT_DIR/screen-share/osx-x64/native/bin" "$OUT_DIR/screen-share/osx-arm64/native/bin"
curl -fsSL "https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-darwin-x64.gz" \
  | gunzip > "$OUT_DIR/screen-share/osx-x64/native/bin/ffmpeg"
curl -fsSL "https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1/ffmpeg-darwin-arm64.gz" \
  | gunzip > "$OUT_DIR/screen-share/osx-arm64/native/bin/ffmpeg"
chmod 0755 "$OUT_DIR/screen-share/osx-x64/native/bin/ffmpeg" "$OUT_DIR/screen-share/osx-arm64/native/bin/ffmpeg"
file "$OUT_DIR/screen-share/osx-x64/native/bin/ffmpeg" "$OUT_DIR/screen-share/osx-arm64/native/bin/ffmpeg"

echo "=== Downloading Linux static FFmpeg (BtbN LGPL: VA-API / NVENC / xcbgrab) ==="
mkdir -p "$OUT_DIR/screen-share/linux-x64/native/bin" "$OUT_DIR/screen-share/linux-arm64/native/bin"
curl -fsSL "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-lgpl.tar.xz" \
  -o "$WORK/ffmpeg-linux64.tar.xz"
tar -xJf "$WORK/ffmpeg-linux64.tar.xz" --wildcards --strip-components=2 -C "$OUT_DIR/screen-share/linux-x64/native/bin" '*/bin/ffmpeg'
chmod 0755 "$OUT_DIR/screen-share/linux-x64/native/bin/ffmpeg"

curl -fsSL "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-lgpl.tar.xz" \
  -o "$WORK/ffmpeg-linuxarm64.tar.xz"
tar -xJf "$WORK/ffmpeg-linuxarm64.tar.xz" --wildcards --strip-components=2 -C "$OUT_DIR/screen-share/linux-arm64/native/bin" '*/bin/ffmpeg'
chmod 0755 "$OUT_DIR/screen-share/linux-arm64/native/bin/ffmpeg"

echo "=== Verifying linux-x64 FFmpeg hardware encoders ==="
"$OUT_DIR/screen-share/linux-x64/native/bin/ffmpeg" -hide_banner -encoders | grep -E 'h264_vaapi|hevc_vaapi|h264_nvenc|hevc_nvenc'

# ---------------- 2. Linux .deb extraction helper (amd64 & arm64) ----------------
prepare_apt_arch() {
  local arch="$1"
  local root="$WORK/apt-$arch"
  mkdir -p "$root/lists/partial" "$root/archives/partial" "$root/etc/apt/sources.list.d" "$root/var/lib/dpkg"
  touch "$root/var/lib/dpkg/status"
  if [ "$arch" = "amd64" ]; then
    cat > "$root/etc/apt/sources.list" <<'EOF'
deb [arch=amd64] http://archive.ubuntu.com/ubuntu jammy main universe
deb [arch=amd64] http://archive.ubuntu.com/ubuntu jammy-updates main universe
deb [arch=amd64] http://security.ubuntu.com/ubuntu jammy-security main universe
EOF
  else
    cat > "$root/etc/apt/sources.list" <<'EOF'
deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports jammy main universe
deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports jammy-updates main universe
deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports jammy-security main universe
EOF
  fi
  apt-get -qq \
    -o "APT::Architecture=$arch" \
    -o "APT::Architectures::=$arch" \
    -o "Dir::Etc::sourcelist=$root/etc/apt/sources.list" \
    -o "Dir::Etc::sourceparts=-" \
    -o "Dir::State::lists=$root/lists" \
    -o "Dir::Cache::archives=$root/archives" \
    -o "Dir::State::status=$root/var/lib/dpkg/status" \
    update
}

extract_debs() {
  local arch="$1"
  local dest="$2"
  shift 2
  local root="$WORK/apt-$arch"
  local dl="$WORK/dl-$arch-$(date +%s%N)"
  mkdir -p "$dl" "$dest"
  (
    cd "$dl"
    apt-get -qq \
      -o "APT::Architecture=$arch" \
      -o "APT::Architectures::=$arch" \
      -o "Dir::Etc::sourcelist=$root/etc/apt/sources.list" \
      -o "Dir::Etc::sourceparts=-" \
      -o "Dir::State::lists=$root/lists" \
      -o "Dir::Cache::archives=$root/archives" \
      -o "Dir::State::status=$root/var/lib/dpkg/status" \
      download "$@"
  )
  for deb in "$dl"/*.deb; do
    dpkg-deb -x "$deb" "$dest"
  done
}

# Copy resolved shared library (dereferencing symlinks so soname is a real file) and patch RPATH=$ORIGIN
copy_so_files() {
  local extract_root="$1"
  local target_lib="$2"
  shift 2
  mkdir -p "$target_lib"
  for soname in "$@"; do
    local found=""
    found="$(find "$extract_root" \( -type f -o -type l \) -name "$soname" | head -n 1 || true)"
    if [ -z "$found" ]; then
      echo "ERROR: $soname not found in $extract_root" >&2
      exit 1
    fi
    cp -L "$found" "$target_lib/$soname"
    chmod 0755 "$target_lib/$soname"
    patchelf --set-rpath '$ORIGIN' "$target_lib/$soname"
  done
}

copy_bins() {
  local extract_root="$1"
  local target_bin="$2"
  shift 2
  mkdir -p "$target_bin"
  for name in "$@"; do
    local found=""
    found="$(find "$extract_root/usr/bin" \( -type f -o -type l \) -name "$name" | head -n 1 || true)"
    if [ -z "$found" ]; then
      echo "ERROR: binary $name not found in $extract_root/usr/bin" >&2
      exit 1
    fi
    cp -L "$found" "$target_bin/$name"
    chmod 0755 "$target_bin/$name"
    patchelf --set-rpath '$ORIGIN/../lib' "$target_bin/$name"
  done
}

prepare_apt_arch amd64
prepare_apt_arch arm64

for pair in "amd64:linux-x64" "arm64:linux-arm64"; do
  arch="${pair%%:*}"
  rid="${pair##*:}"
  echo "=== Bundling Linux packages for $rid ($arch) ==="

  # --- ScreenShare X11 libs ---
  ss_root="$WORK/ss-$arch"
  extract_debs "$arch" "$ss_root" \
    libx11-6 libxfixes3 libxtst6 libxrandr2 libxext6 libxrender1 libxcb1 libxau6 libxdmcp6 libbsd0 libmd0
  copy_so_files "$ss_root" "$OUT_DIR/screen-share/$rid/native/lib" \
    libX11.so.6 libXfixes.so.3 libXtst.so.6 libXrandr.so.2 libXext.so.6 libXrender.so.1 \
    libxcb.so.1 libXau.so.6 libXdmcp.so.6 libbsd.so.0 libmd.so.0

  # --- MouseShare X11 libs ---
  ms_root="$WORK/ms-$arch"
  extract_debs "$arch" "$ms_root" \
    libx11-6 libxtst6 libxi6 libxfixes3 libxrandr2 libxext6 libxrender1 libxcb1 libxau6 libxdmcp6 libbsd0 libmd0
  copy_so_files "$ms_root" "$OUT_DIR/mouse-share/$rid/native/lib" \
    libX11.so.6 libXtst.so.6 libXi.so.6 libXfixes.so.3 libXrandr.so.2 libXext.so.6 libXrender.so.1 \
    libxcb.so.1 libXau.so.6 libXdmcp.so.6 libbsd.so.0 libmd.so.0

  # --- ClipboardShare tools + X11/Wayland libs ---
  cs_root="$WORK/cs-$arch"
  extract_debs "$arch" "$cs_root" \
    wl-clipboard xclip xsel libwayland-client0 libffi8 \
    libx11-6 libxmu6 libxt6 libsm6 libice6 libxext6 libxcb1 libxau6 libxdmcp6 libbsd0 libmd0 libuuid1
  copy_bins "$cs_root" "$OUT_DIR/clipboard-share/$rid/native/bin" \
    wl-copy wl-paste xclip xsel
  copy_so_files "$cs_root" "$OUT_DIR/clipboard-share/$rid/native/lib" \
    libwayland-client.so.0 libffi.so.8 \
    libX11.so.6 libXmu.so.6 libXt.so.6 libSM.so.6 libICE.so.6 libXext.so.6 \
    libxcb.so.1 libXau.so.6 libXdmcp.so.6 libbsd.so.0 libmd.so.0 libuuid.so.1
done

echo "=== Smoke testing linux-x64 bundled clipboard tools ==="
for bin in wl-copy wl-paste xclip xsel; do
  p="$OUT_DIR/clipboard-share/linux-x64/native/bin/$bin"
  echo "--- ldd $bin ---"
  ldd "$p"
  if ldd "$p" | grep -q 'not found'; then
    echo "ERROR: unresolved shared library in $p" >&2
    exit 1
  fi
done
"$OUT_DIR/clipboard-share/linux-x64/native/bin/wl-copy" --version
"$OUT_DIR/clipboard-share/linux-x64/native/bin/wl-paste" --version
"$OUT_DIR/clipboard-share/linux-x64/native/bin/xclip" -version 2>&1 | head -n 2
"$OUT_DIR/clipboard-share/linux-x64/native/bin/xsel" --version

echo "=== Bundled native-deps summary ==="
du -sh "$OUT_DIR"/*/*
