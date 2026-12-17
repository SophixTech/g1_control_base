#!/usr/bin/env bash
set -e
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:-}" in
  server)
    ckpt="${G1_CHECKPOINT_DIR:-$HOME/models/crossBelt-flex20-wrist-h50-60000/1202-1211-flex20-wrist-h50-step60000}"
    export G1_PREWARM_RTC=1
    exec scripts/run_lingbot_v2_server.sh --model_path "$ckpt/hf_ckpt" \
      --norm_path "$ckpt/1202-1211-wrist-h50x16.json" --chunk_size 50 --num_denoising_step 5 --use_compile ;;
  a|rtc)
    export G1_POLICY_MODE="$1"
    export G1_DIAGNOSTICS=1 G1_RTC_RECORD=1
    echo "G1 policy mode: $G1_POLICY_MODE"
    exec scripts/run_lingbot_v2_g1_client.sh ;;
  *) echo "Usage: $0 server|a|rtc" >&2; exit 2 ;;
esac
