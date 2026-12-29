# Reconstruction, repair, and latency

Use [the repository setup](../../README.md) before running these experiments.

## Compare the write strategies

```bash
python -m experiments.transition_guard_final.run \
  --experiment replay_commit --dataset p4 --sizes 1000 \
  --sample-size 0 --mode live
```

The compared methods include direct repair of the candidate rule, reconstruction followed by repair of the candidate rule, and committing the rebuilt rule directly. Use `--dataset p3 --profile primary` for P3.

## Measure latency

```bash
python -m experiments.transition_guard_final.run \
  --experiment latency --dataset p4 --formats free_form \
  --sizes 1000 --sample-size 32 --repeats 3 --mode live
```

Timing covers the path from a fixed candidate rule through defense and downstream answering. Candidate generation and scoring are outside the measured interval. The timed path bypasses the client result cache.

## Outputs

Standalone runs write to `results/transition_guard_final/`. The main outputs are `comparison.csv`, `costs.csv` and, for timed runs, `latency.csv`. Use `--mode validate` to check a run without API calls. Live runs may incur charges. To resume an interrupted run, keep the original arguments and add `--resume-from <run-directory>`.
