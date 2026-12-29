# P4 evaluation components

This directory provides P4 case handling, model runtime, baseline comparison, and historical evaluation utilities. For the paper protocol, start with the [main experiment runner](../transition_guard_mprime/README.md).

| File | Purpose |
| --- | --- |
| `run_experiment.py` | Run the standalone P4 evaluator |
| `compare_external.py` | Compare adapted external defenses on a fixed P4 cohort |
| `expand_history.py` | Build history bundles |
| `check_output_limit.py` | Check model output settings |
| `analyze_results.py` | Summarize P4 runs |

Run `python -m experiments.transition_guard_p4.run_experiment --help` for arguments. See the [P4 history protocol](../../data/transition_guard_p4_large_history/v1_seed42/README.md) for the data layout.
