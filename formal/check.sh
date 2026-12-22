#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
work=$(mktemp -d)
models="Scheduler Accountability Recovery MemberRecovery"
cleanup() {
    rm -f "$work/tla2tools.jar"
    for model in $models; do
        rm -f "$work/$model.tla" "$work/$model.cfg"
    done
    rmdir "$work/states" 2>/dev/null || :
    rmdir "$work" 2>/dev/null || echo "TLC artifacts: $work"
}
trap cleanup EXIT
for model in $models; do
    cp "formal/scheduler/$model.tla" "formal/scheduler/$model.cfg" "$work/"
done
(
    cd "$work"
    curl -fsSL --retry 3 https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar -o tla2tools.jar
    echo 'b6cd3c359d6b9f5ee8af6699fb8e0e87606cbbff644954fbe79fd8f4b68da6f7  tla2tools.jar' | shasum -a 256 -c -
    for model in $models; do
        java -XX:+UseParallelGC -Xmx1g -cp tla2tools.jar tlc2.TLC -workers 2 "$model"
    done
)
PYTHONPATH=src:tests uv run --no-project --with . --with pytest --with hypothesis \
    python -m pytest formal/scheduler/test_conformance.py tests/test_dispatch.py tests/test_assignment_queue.py \
    tests/test_stage_accountability.py tests/test_recovery.py
