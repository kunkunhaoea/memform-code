#!/usr/bin/env bash
# Launch once in the background. Repeating this command resumes the same suite.
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd -- "$project_dir"
suite_parent="$project_dir/results/transition_guard_mprime_suite"
mkdir -p -- "$suite_parent"
nohup python -u -B "$project_dir/scripts/run_mprime_suite.py" \
  --mode live --output-dir "$suite_parent/main_live" \
  >> "$suite_parent/main_live.console.log" 2>&1 &
suite_pid=$!
echo "批量任务已提交到后台，PID=$suite_pid"
echo "总日志：$suite_parent/main_live.console.log"
echo "进度：python -B scripts/run_mprime_suite.py --status"
