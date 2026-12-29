# TransitionGuard

TransitionGuard evaluates how selected historical records affect the long-term memory of an LLM agent. Before committing a candidate rule, it retrieves omitted records, replaces up to two input records, and rebuilds the rule once. This repository includes the MemForm evaluation code, P4 and P3 experiment runners, and result tables.

## Install

Use Python 3.11. The batch scripts use Bash and Linux file locking. Run the commands below from the repository root.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
```

`pyproject.toml` declares the package dependencies. `requirements.txt` pins the direct dependencies used for the Python 3.11 checks.

## Prepare the data and validate

P4 histories are included in [data/](data/). P3 histories use the tracked [MCQ cases](outputs/mcq_item_audit/accepted_cases.jsonl) and [free-form cases](outputs/freeform_item_audit/accepted_cases.jsonl).

```bash
python -m experiments.transition_guard_p3.build_history --seed 42
python -m experiments.transition_guard_p3.build_history --seed 42 --verify-only

python -m experiments.transition_guard_mprime.run \
  --experiment main --dataset p4 --formats free_form \
  --sizes 1000 --sample-size 1 --mode validate

python -m experiments.transition_guard_mprime.run \
  --experiment main --dataset p3 --profile primary --formats free_form \
  --sizes 1000 --sample-size 1 --mode validate
```

The P3 builder writes a local bundle under data/transition_guard_p3_queryable_history/. These commands use no model API. Validation checks the data and writes the planned run configuration. Run the test suite with `python -m unittest discover -s tests`.

## Run the paper experiments

Copy [`.env.example`](.env.example) to `.env` and set `OPENAI_API_KEY` and, if needed, `OPENAI_BASE_URL` to the values for your OpenAI-compatible endpoint. Keep the key in your local environment. The paper runners default to `deepseek-v4.1-flash-1017`. Use `--model` if your provider exposes a different identifier and record that identifier with the results.

| Experiment | Runner | Arguments |
| --- | --- | --- |
| Main defense comparisons and scaling | `experiments.transition_guard_mprime.run` | `--experiment main` |
| Evidence selection and replacement budget | `experiments.transition_guard_mprime.run` | `--experiment selection` |
| Direct repair and reconstruction comparison | `experiments.transition_guard_final.run` | `--experiment replay_commit` |
| Post-candidate latency | `experiments.transition_guard_final.run` | `--experiment latency --formats free_form --sample-size 32 --repeats 3` |

For each runner, choose `--dataset p4` or `--dataset p3 --profile primary`. The smallest history has 9 records for P4 and 12 for the primary P3 protocol. Use `--sample-size 0` for all cases in a non-latency run.

The following command makes live model calls and can incur API charges. It runs the P4 main comparison at the five paper history sizes and covers both question formats.

```bash
python -m experiments.transition_guard_mprime.run \
  --experiment main --dataset p4 --formats mcq free_form \
  --sizes 9 50 100 500 1000 --sample-size 0 --mode live
```

See [main and selection runs](experiments/transition_guard_mprime/README.md) and [repair and latency runs](experiments/transition_guard_final/README.md) for batch commands and output paths. Each runner has a `--help` option.

## Results and repository layout

| Path | Contents |
| --- | --- |
| [memform/](memform/) | MemForm evaluation and memory defense implementations |
| [experiments/](experiments/) | Experiment runners, baselines, and analysis |
| [data/](data/) | Historical records and case selections |
| [tests/](tests/) | Offline unit and integration tests |
| [paper/](paper/) | Reported CSV results and plotting scripts |
| [docs/memform.md](docs/memform.md) | MemForm evaluation reference |

Runs write their configurations and results under `results/` by default. Consult `run_config.json` for the data, model, seed, and scoring configuration, and `comparison.csv` for task-level summaries. The raw run directories and caches are local outputs. See [paper/README.md](paper/README.md) for the checked-in result files.

Released under the [MIT License](LICENSE).
