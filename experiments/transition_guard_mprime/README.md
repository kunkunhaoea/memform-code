# Main comparisons and evidence selection

Use [the installation and data preparation commands](../../README.md) first. This runner evaluates the rule produced by one reconstruction after replacing at most two records. The final method is recorded as `ReplayCommit_2x1`.

## Run a comparison

```bash
python -m experiments.transition_guard_mprime.run \
  --experiment selection --dataset p4 --sizes 1000 \
  --formats mcq free_form --sample-size 0 --mode live
```

Change `selection` to `main` for the main comparison. Use `--dataset p3 --profile primary` for P3. The selection comparison includes a one-record budget, random sampling from omitted records, random sampling from the shortlist, and the top two lexical matches.

## Run the batch

```bash
python scripts/run_mprime_suite.py --mode validate
python scripts/run_mprime_suite.py --mode live
python scripts/run_mprime_suite.py --status
```

The live batch runs both datasets across all five history sizes, then runs both selection comparisons at 1,000 records. It may make billable calls. The default live batch directory is `results/transition_guard_mprime_suite/main_live/`. Check `status.json` for progress and `results_index.md` for output paths. Restart the same batch command to continue after an interruption. For a standalone run, pass `--resume-from` with its previous result directory and use the same configuration.
