#!/usr/bin/env bash
# Run from the repository root with the development environment activated.
set -euo pipefail
root=$PWD
base=c5cfec621634eaa0294b232d3a06f2c93f4ade0e
coverage=57923bd5a0540b3570f23e728d9edb65cec315f8
suite=test-int/semantic
mkdir -p "$root/.benchmarks"
out=$(mktemp -d "$root/.benchmarks/needle-XXXXXXXX")
echo "Logs in $out"
export BASIC_MEMORY_ENV=test BM_NEEDLE=1 LOGURU_LEVEL=WARNING
export BM_NEEDLE_DATA="${BM_NEEDLE_DATA:-$root/benchmarks/benchmarks/generated/locomo}"
export PYTHONPATH="$root/src:$root/test-int"
run() {
    echo "Running $1"
    local log="$out/$1"
    shift
    pytest --timeout=1200 --no-cov -qs "$@" >"$log" 2>&1 || { tail -60 "$log"; exit 1; }
    grep -E '^(BACKUP|PATH|LITERAL|BUILD|VOCAB)|passed' "$log"
}
for db in sqlite postgres; do
    export BM_NEEDLE_DB=$db
    run "literal-$db" "$suite/test_needle_literal.py"
    run "scale-$db" "$suite/test_needle_scale.py"
done
if [[ ${1:-} == --synthetic ]]; then exit 0; fi
test -f "$BM_NEEDLE_DATA/queries.json"
# Apply only the reviewed diff to a disposable copy of the same baseline.
git diff --quiet "$base" -- src || { echo "Use the pinned experiment branch"; exit 1; }
git cat-file -e "$coverage^{commit}" || git fetch origin refs/pull/2433/head
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
git archive "$base" | tar -xf - -C "$scratch"
git diff "$base...$coverage" | (cd "$scratch" && git apply -)
cp "$suite"/test_needle_{benchmark,scale}.py "$scratch/$suite/"
for db in sqlite postgres; do
    export BM_NEEDLE_DB=$db BM_NEEDLE_POLICIES=main,rare,guarded
    run "$db-main" "$suite/test_needle_benchmark.py"
    (
        cd "$scratch"
        export PYTHONPATH="$scratch/src:$scratch/test-int" BM_NEEDLE_POLICIES=coverage
        run "$db-coverage" "$suite/test_needle_scale.py::test_backup_control" \
            "$suite/test_needle_benchmark.py"
    )
done
python "$suite/needle_report.py" "$out"
