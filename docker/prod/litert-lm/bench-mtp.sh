#!/usr/bin/env bash
# Benchmark MTP (speculative decoding) on vs off with the PROD litert-lm config.
# Run on the Pi (host `rpi`), from docker/prod/litert-lm:  ./bench-mtp.sh
#
# Prod = gemma4-e2b, cpu backend, YNNPACK on (Dockerfile patch), max_num_tokens
# 16384, image litert-lm-rpi5:local, registry volume litert_litert-registry.
# The server is stopped first so the benchmark gets the whole 7 GB / all cores
# (two engines would not fit and would skew timings).
set -euo pipefail

IMAGE="${IMAGE:-litert-lm-rpi5:local}"
VOL="${VOL:-litert_litert-registry}"
MODEL="${MODEL:-gemma4-e2b}"
BACKEND="${BACKEND:-cpu}"
MAXTOK="${MAXTOK:-16384}"
RUNS="${RUNS:-5}"
OUT="${OUT:-bench-mtp-$(date +%Y%m%d-%H%M%S).log}"

echo "== stopping litert-lm (restarted at the end) ==" | tee "$OUT"
docker stop litert-lm-1 >/dev/null 2>&1 || true
trap 'docker start litert-lm-1 >/dev/null 2>&1 || true' EXIT

run() { # mtp prefill decode
  echo "--- MTP=$1 prefill=$2 decode=$3 ($(date +%T)) ---" | tee -a "$OUT"
  docker run --rm --privileged --memory 7g --memory-swap 7g \
    -v "$VOL":/root/.litert-lm --entrypoint litert-lm "$IMAGE" \
    benchmark "$MODEL" --backend "$BACKEND" --enable-ynnpack \
    --max-num-tokens "$MAXTOK" --speculative-decoding "$1" \
    --prefill-tokens "$2" --decode-tokens "$3" --runs "$RUNS" 2>&1 \
    | grep -E "Speculative|Backend|Prefill speed|Decode speed|Init time|first token|rror|not support" \
    | tee -a "$OUT"
}

# Same shape as the 2026-10-07 baseline (1024/256) plus a short-prompt/long-decode
# and a long-prompt case. Order alternates off/on to cancel thermal drift.
for shape in "1024 256" "128 512" "4096 256"; do
  set -- $shape
  run false "$1" "$2"; run true "$1" "$2"; run false "$1" "$2"; run true "$1" "$2"
done
echo "== done; log: $OUT ==" | tee -a "$OUT"
