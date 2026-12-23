#!/usr/bin/env bash
# Build a local whisper.cpp with the Vulkan backend (CPU fallback if glslc is absent).
# Installs into ~/.local/share/voicetype/whisper. No root required.
set -euo pipefail

PREFIX="${VOICETYPE_WHISPER_PREFIX:-$HOME/.local/share/voicetype/whisper}"
DEPS="${VOICETYPE_DEPS_PREFIX:-$HOME/.local/share/voicetype/deps}"
BUILD_DIR="${VOICETYPE_BUILD_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/voicetype-whisper-build}"
JOBS="${JOBS:-2}"

for cmd in git cmake ninja; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "error: $cmd is required" >&2
    exit 1
  fi
done

mkdir -p "$BUILD_DIR" "$PREFIX" "$DEPS"

if [[ ! -d "$BUILD_DIR/whisper.cpp/.git" ]]; then
  echo "==> cloning whisper.cpp"
  git clone --depth 1 https://github.com/ggerganov/whisper.cpp "$BUILD_DIR/whisper.cpp"
fi

# whisper.cpp's Vulkan backend needs SPIRV-Headers' CMake package.
if [[ -z "$(find "$DEPS" -name 'SPIRV-HeadersConfig.cmake' -print -quit)" ]]; then
  echo "==> installing SPIRV-Headers into $DEPS"
  if [[ ! -d "$BUILD_DIR/SPIRV-Headers/.git" ]]; then
    git clone --depth 1 https://github.com/KhronosGroup/SPIRV-Headers "$BUILD_DIR/SPIRV-Headers"
  fi
  cmake -S "$BUILD_DIR/SPIRV-Headers" -B "$BUILD_DIR/spirv-build" -G Ninja \
        -DCMAKE_INSTALL_PREFIX="$DEPS"
  cmake --build "$BUILD_DIR/spirv-build" --target install
fi

VULKAN=ON
if ! command -v glslc >/dev/null 2>&1; then
  echo "warning: glslc not found; building CPU-only whisper.cpp" >&2
  VULKAN=OFF
fi

echo "==> configuring whisper.cpp (Vulkan=$VULKAN)"
cmake -S "$BUILD_DIR/whisper.cpp" -B "$BUILD_DIR/whisper.cpp/build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DGGML_VULKAN="$VULKAN" \
  -DWHISPER_BUILD_TESTS=OFF \
  -DWHISPER_BUILD_SERVER=OFF \
  -DCMAKE_PREFIX_PATH="$DEPS" \
  -DCMAKE_CXX_FLAGS="-I$DEPS/include" \
  -DCMAKE_C_FLAGS="-I$DEPS/include" \
  -DCMAKE_INSTALL_PREFIX="$PREFIX"

echo "==> building whisper.cpp (jobs=$JOBS)"
cmake --build "$BUILD_DIR/whisper.cpp/build" --config Release -j "$JOBS"

echo "==> installing to $PREFIX"
cmake --install "$BUILD_DIR/whisper.cpp/build"

echo "done: $PREFIX/bin/whisper-cli"
