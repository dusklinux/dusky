#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -eq 0 ]]; then
  echo "ERROR: Run setup.sh as your normal user, not as root or via sudo." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/qwen4_chat"
SRC_DIR="${QWEN4_SRC_DIR:-${DATA_DIR}/llama.cpp}"
BIN_LINK="${XDG_BIN_HOME:-${HOME}/.local/bin}/qwen4-chat"
REPO_URL="${QWEN4_REPO_URL:-https://github.com/ggml-org/llama.cpp.git}"
DEFAULT_MODEL="/mnt/media/downloads/llm/models/OBLITERATUS/Qwen4-35B-A3B-OBLITERATED/Qwen4-35B-A3B-OBLITERATED-Q4_K_M-00001-of-00003.gguf"
MODEL_PATH="${QWEN4_MODEL:-$DEFAULT_MODEL}"

FORCE_REBUILD=0
OFFLINE=0

for arg in "$@"; do
  case "$arg" in
    --force) FORCE_REBUILD=1 ;;
    --offline) OFFLINE=1 ;;
    -h|--help)
      echo "Usage: setup.sh [--force] [--offline]"
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

detect_cuda_archs() {
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    return 0
  fi
  nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | awk '
    {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $0)
      if ($0 ~ /^[0-9]+\.[0-9]+$/) {
        gsub(/\./, "", $0)
        if (!seen[$0]++) out = (out == "" ? $0 : out ";" $0)
      }
    }
    END { if (out != "") print out }
  '
}

if [[ ! -r "$MODEL_PATH" ]]; then
  echo "WARNING: Model not currently readable at ${MODEL_PATH} (ensure /mnt/media is mounted before running qwen4-chat)." >&2
fi

CLI_BIN="${SRC_DIR}/build/bin/llama-cli"
if [[ $FORCE_REBUILD -eq 1 || ! -x "$CLI_BIN" ]]; then
  if [[ $OFFLINE -eq 0 ]]; then
    mkdir -p "$(dirname "$SRC_DIR")"
    if [[ -d "${SRC_DIR}/.git" ]]; then
      git -C "$SRC_DIR" fetch --depth 1 --no-tags origin master
      git -C "$SRC_DIR" checkout -B master FETCH_HEAD
      git -C "$SRC_DIR" reset --hard FETCH_HEAD
      git -C "$SRC_DIR" clean -fdx
    else
      rm -rf "$SRC_DIR"
      git clone --depth 1 --single-branch --branch master --no-tags "$REPO_URL" "$SRC_DIR"
    fi
  fi

  CUDA_ARCHS="${QWEN4_CUDA_ARCHS:-$(detect_cuda_archs)}"
  if [[ -z "$CUDA_ARCHS" ]]; then
    echo "ERROR: Could not detect NVIDIA GPU compute capability via nvidia-smi." >&2
    exit 1
  fi

  NVCC_BIN="$(command -v nvcc || echo /opt/cuda/bin/nvcc)"
  CUDA_HOST_CXX="${NVCC_CCBIN:-/usr/bin/g++}"
  export CCACHE_DISABLE=1 CUDAHOSTCXX="$CUDA_HOST_CXX"

  rm -rf "${SRC_DIR}/build"
  cmake -S "$SRC_DIR" -B "${SRC_DIR}/build" -G Ninja \
    -DCMAKE_C_COMPILER=/usr/bin/clang \
    -DCMAKE_CXX_COMPILER=/usr/bin/clang++ \
    -DCMAKE_CUDA_COMPILER="$NVCC_BIN" \
    -DCMAKE_CUDA_HOST_COMPILER="$CUDA_HOST_CXX" \
    -DCMAKE_C_COMPILER_LAUNCHER="" \
    -DCMAKE_CXX_COMPILER_LAUNCHER="" \
    -DCMAKE_CUDA_COMPILER_LAUNCHER="" \
    -DGGML_CUDA=ON \
    -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCHS" \
    -DGGML_NATIVE=ON \
    -DGGML_OPENMP=ON \
    -DLLAMA_BUILD_TESTS=OFF \
    -DLLAMA_BUILD_EXAMPLES=OFF \
    -DLLAMA_BUILD_TOOLS=ON \
    -DLLAMA_BUILD_SERVER=ON \
    -DCMAKE_BUILD_TYPE=Release

  cmake --build "${SRC_DIR}/build" -j "$(nproc)" --target llama-cli llama-bench llama-server
fi

chmod +x "${SCRIPT_DIR}/qwen4-chat" "${SCRIPT_DIR}/qwen4-server" "${SCRIPT_DIR}/setup.sh"
mkdir -p "$(dirname "$BIN_LINK")"
ln -sfn "${SCRIPT_DIR}/qwen4-chat" "$BIN_LINK"
ln -sfn "${SCRIPT_DIR}/qwen4-server" "$(dirname "$BIN_LINK")/qwen4-server"

echo "Setup complete. Launch terminal chat with: qwen4-chat (or server for OpenCode with: qwen4-server)"
