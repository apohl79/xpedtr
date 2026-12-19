#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -f "$work/tla2tools.jar" "$work/Scheduler.tla" "$work/Scheduler.cfg"; rmdir "$work/states" 2>/dev/null || :; rmdir "$work" 2>/dev/null || echo "TLC artifacts: $work"' EXIT
cp formal/scheduler/Scheduler.tla formal/scheduler/Scheduler.cfg "$work/"
(
    cd "$work"
    curl -fsSL --retry 3 https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar -o tla2tools.jar
    echo 'b6cd3c359d6b9f5ee8af6699fb8e0e87606cbbff644954fbe79fd8f4b68da6f7  tla2tools.jar' | shasum -a 256 -c -
    java -XX:+UseParallelGC -Xmx1g -cp tla2tools.jar tlc2.TLC -workers 2 Scheduler
)
PYTHONPATH=src:tests uv run --no-project --with . --with pytest --with hypothesis \
    python -m pytest formal/scheduler/test_conformance.py tests/test_dispatch.py tests/test_assignment_queue.py
