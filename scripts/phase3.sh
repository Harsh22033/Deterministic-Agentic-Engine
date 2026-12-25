#!/usr/bin/env bash
# CPU only. Artifacts stay on the WSL filesystem outside the project.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD"
command -v uv >/dev/null || export PATH="$HOME/.hermes/bin:$PATH"
umask 077
py=.venv/bin/python
root="$HOME/.cache/industrial-agent-engine/phase3"
lock() { "$py" -c 'import json,sys; print(json.load(open("phase3.lock.json"))[sys.argv[1]])' "$1"; }
rev=$(lock llama_cpp_revision)
src="$root/llama-$rev"
bin="$src/build/bin/llama-server"
model="$root/$(lock file)"
digest=$(lock sha256)
check() { printf '%s  %s\n' "$digest" "$1" | sha256sum --check --status; }
fetch_model() {
    mkdir -p "$root"
    if [[ -f "$model" ]]; then
        check "$model" || { echo "Existing GGUF failed checksum. Move it aside and retry." >&2; return 1; }
    else
        if ! check "$model.part" 2>/dev/null; then
            curl --fail --location --proto '=https' --connect-timeout 15 --continue-at - \
                --output "$model.part" "https://huggingface.co/$(lock repository)/resolve/$(lock revision)/$(lock file)"
        fi
        check "$model.part" || { echo "Checksum failed. Inspect or move $model.part before retrying." >&2; return 1; }
        mv "$model.part" "$model"
    fi
    echo "Verified $(lock file) at $(lock revision)"
}
build() {
    mkdir -p "$src"
    [[ -d "$src/.git" ]] || git init -q "$src"
    if [[ "$(git -C "$src" rev-parse HEAD 2>/dev/null || true)" != "$rev" ]]; then
        git -C "$src" fetch --depth 1 https://github.com/ggml-org/llama.cpp.git "refs/tags/$(lock llama_cpp_tag)"
        [[ "$(git -C "$src" rev-parse 'FETCH_HEAD^{commit}')" == "$rev" ]] || { echo 'Unexpected upstream revision'; return 1; }
        git -C "$src" checkout --detach "$rev"
    fi
    git -C "$src" diff --quiet HEAD || { echo "Unexpected changes in llama.cpp checkout"; return 1; }
    [[ -x "$bin" ]] && return 0
    if command -v cmake >/dev/null; then
        cm=(cmake)
    else
        cm=(uv run --no-project --isolated --python "$PWD/$py" --with cmake==3.31.6 cmake)
    fi
    "${cm[@]}" -S "$src" -B "$src/build" -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON \
      -DGGML_CUDA=OFF -DGGML_VULKAN=OFF -DLLAMA_BUILD_SERVER=ON -DLLAMA_BUILD_TESTS=OFF \
      -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_UI=OFF -DLLAMA_CURL=OFF -DLLAMA_OPENSSL=OFF
    "${cm[@]}" --build "$src/build" --target llama-server -j 2
}
serve() {
    [[ -x "$bin" ]] && check "$model" || { echo "Run install first"; return 1; }
    if [[ -f "$root/pid" ]] && kill -0 "$(cat "$root/pid")" 2>/dev/null; then
        echo "Existing server PID in $root/pid. Check it before restarting."; return 1
    fi
    echo $$ > "$root/pid"
    exec "$bin" -m "$model" --host 127.0.0.1 --port 8081 -ngl 0 -np 1 -t 4 -tb 4 \
        -c "${IAE_CONTEXT:-4096}" --no-context-shift --no-webui --jinja \
        --chat-template-kwargs '{"enable_thinking":false}'
}
case "${1:-help}" in
    install) fetch_model; build ;;
    model) fetch_model ;;
    build) build ;;
    serve) serve ;;
    migrate) bash scripts/phase2.sh migrate; "$py" -c 'from industrial.planning.audit import ready; ready()' ;;
    test-db) bash scripts/phase2.sh test ;;
    api) exec bash scripts/phase2.sh serve ;;
    dashboard) exec .venv/bin/streamlit run streamlit_app.py --server.address 127.0.0.1 ;;
    offline) IAE_PG_TEST=0 "$py" -m pytest -q tests ;;
    docs) "$py" scripts/phase2_docs.py ;;
    diagnose)
        check "$model" || { echo "Missing or invalid pinned model"; exit 1; }
        shift
        (( $# > 0 )) || { echo 'Usage: bash scripts/phase3.sh diagnose "question"'; exit 2; }
        "$py" -m industrial.planning.diagnostic "$@" ;;
    pilot|evaluate)
        check "$model" || { echo "Missing or invalid pinned model"; exit 1; }
        "$py" -m industrial.planning.evaluate "$1" ;;
    *) echo "Usage: bash scripts/phase3.sh install|model|build|serve|migrate|test-db|diagnose|pilot|evaluate|api|dashboard|offline|docs"; exit 2 ;;
esac
