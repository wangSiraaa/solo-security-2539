#!/bin/sh
# geometry round-trip self-test, the full acceptance drill, then the
# sealing-station access-control self-test and end-to-end sealing drill
set -e
cd "$(dirname "$0")"
python3 tests/roundtrip.py
python3 demo/run_demo.py
python3 tests/sealing.py
python3 demo/run_sealing_demo.py
