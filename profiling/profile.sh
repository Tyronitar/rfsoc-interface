#!/usr/bin/env bash
# Run the data pipeline profiling cases under a chosen tool.
#
# Usage:
#   profiling/profile.sh MODE [CASE ...] [-- EXTRA run_case.py ARGS]
#
# MODE:
#   bench    No profiler. Clean wall time / CPU / peak RSS per stage (stages.json).
#   pyspy    py-spy sampling profile (speedscope JSON; open at https://www.speedscope.app
#            or `npx speedscope FILE`). Includes native frames and idle (I/O) time.
#   memray   memray allocation profile + flamegraph HTML + stats text.
#   cprofile cProfile .prof (view with `poetry run snakeviz FILE`) + top-50 text.
#   line     line_profiler on LINE_TARGETS (comma-separated dotted paths).
#   all      bench, pyspy, memray and cprofile, one after the other.
#
# CASE defaults to all cases: long_beammap large_map small_map long_video short_video focus
#
# Environment:
#   DS="16 4 1"     Downsampling factors to sweep (default "16 4").
#   REPEAT=3        Repeats per bench run (default 1).
#   RESULTS=dir     Results root (default profiling/results/<timestamp>).
#   LINE_TARGETS=   e.g. rfsocinterface.core.data.map.BinTODIntoMap._run
#   MEMRAY_ARGS=    Extra memray args (default "--native --aggregate").
#                   Drop --aggregate to get a temporal flamegraph (much bigger files).
#
# Examples:
#   profiling/profile.sh bench small_map short_video
#   DS="16 4 1" REPEAT=3 profiling/profile.sh bench
#   profiling/profile.sh memray long_beammap -- --only BinTODIntoMap AnalyzeBeamMap
#   LINE_TARGETS=rfsocinterface.core.data.map profiling/profile.sh line small_map
#
# Cases run one at a time: each run rewrites the dataset's consolidated and processed
# files in /data, so two runs on the same dataset must never overlap. Raw files (TOD,
# AZEL, optcam) are only read.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
cd "$ROOT"

ALL_CASES=(long_beammap large_map small_map long_video short_video focus)

MODE="${1:-}"
if [[ -z "$MODE" || "$MODE" == "-h" || "$MODE" == "--help" ]]; then
    sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'
    exit 0
fi
shift

CASES=()
EXTRA=()
while [[ $# -gt 0 ]]; do
    if [[ "$1" == "--" ]]; then
        shift
        EXTRA=("$@")
        break
    fi
    CASES+=("$1")
    shift
done
[[ ${#CASES[@]} -eq 0 ]] && CASES=("${ALL_CASES[@]}")

DS="${DS:-16 4}"
REPEAT="${REPEAT:-1}"
RESULTS="${RESULTS:-$HERE/results/$(date +%Y%m%d_%H%M%S)}"
MEMRAY_ARGS="${MEMRAY_ARGS:---native --aggregate}"
VENV_BIN="$(poetry env info --path)/bin"
PY="$VENV_BIN/python"
SCRIPT="$HERE/run_case.py"
export MPLBACKEND=Agg

mkdir -p "$RESULTS"
echo "Results: $RESULTS"

# Keep going if one run fails; report failures at the end.
FAILED=()
run() {
    local label="$1"
    shift
    echo
    echo "=== $label"
    echo "+ $*"
    if ! "$@"; then
        echo "!!! $label exited with an error (see its run.log)"
        FAILED+=("$label")
    fi
}

run_mode() {
    local mode="$1" case="$2" ds="$3"
    local out="$RESULTS/$mode/${case}_ds${ds}"
    local args=("$case" --ds "$ds" "${EXTRA[@]}")
    mkdir -p "$out"
    case "$mode" in
        bench)
            for ((i = 1; i <= REPEAT; i++)); do
                local rout="$out"
                [[ "$REPEAT" -gt 1 ]] && rout="$out/rep$i"
                run "bench $case ds=$ds rep $i" \
                    $PY "$SCRIPT" "${args[@]}" --outdir "$rout"
            done
            ;;
        pyspy)
            run "pyspy $case ds=$ds" \
                env PROFILER=py-spy "$VENV_BIN/py-spy" record --native --idle --subprocesses --rate 100 \
                --format speedscope --output "$out/profile.speedscope.json" \
                -- "$PY" "$SCRIPT" "${args[@]}" --outdir "$out"
            ;;
        memray)
            # shellcheck disable=SC2086
            run "memray $case ds=$ds" \
                "$VENV_BIN/memray" run $MEMRAY_ARGS --follow-fork --force \
                --output "$out/memray.bin" "$SCRIPT" "${args[@]}" --outdir "$out"
            if [[ -f "$out/memray.bin" ]]; then
                "$VENV_BIN/memray" flamegraph --force -o "$out/memray_flamegraph.html" \
                    "$out/memray.bin" || true
                COLUMNS=250 "$VENV_BIN/memray" summary "$out/memray.bin" \
                    >"$out/memray_summary.txt" 2>&1 || true
                if [[ "$MEMRAY_ARGS" != *--aggregate* ]]; then
                    "$VENV_BIN/memray" stats "$out/memray.bin" \
                        >"$out/memray_stats.txt" 2>&1 || true
                fi
            fi
            ;;
        cprofile)
            run "cprofile $case ds=$ds" \
                env PROFILER=cProfile "$PY" -m cProfile -o "$out/profile.prof" "$SCRIPT" "${args[@]}" --outdir "$out"
            if [[ -f "$out/profile.prof" ]]; then
                $PY -c "import pstats,sys; s=pstats.Stats(sys.argv[1]); \
s.sort_stats('cumulative').print_stats(50); s.sort_stats('tottime').print_stats(50)" \
                    "$out/profile.prof" >"$out/cprofile_top.txt"
            fi
            ;;
        line)
            if [[ -z "${LINE_TARGETS:-}" ]]; then
                echo "LINE_TARGETS must be set for line mode" >&2
                exit 1
            fi
            run "line $case ds=$ds" \
                "$VENV_BIN/kernprof" -l -q -p "$LINE_TARGETS" -o "$out/profile.lprof" \
                "$SCRIPT" "${args[@]}" --outdir "$out"
            if [[ -f "$out/profile.lprof" ]]; then
                $PY -m line_profiler -mt "$out/profile.lprof" >"$out/line_profile.txt"
            fi
            ;;
        *)
            echo "Unknown mode: $mode" >&2
            exit 1
            ;;
    esac
}

MODES=("$MODE")
[[ "$MODE" == "all" ]] && MODES=(bench pyspy memray cprofile)

for mode in "${MODES[@]}"; do
    for case in "${CASES[@]}"; do
        for ds in $DS; do
            run_mode "$mode" "$case" "$ds"
        done
    done
done

$PY "$HERE/summarize.py" "$RESULTS" | tee "$RESULTS/summary.txt"

if [[ ${#FAILED[@]} -gt 0 ]]; then
    echo
    echo "Runs with errors:"
    printf '  %s\n' "${FAILED[@]}"
    exit 1
fi
