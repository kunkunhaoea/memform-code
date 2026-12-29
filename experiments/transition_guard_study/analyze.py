"""All-task effects, fixed eligibility, utility pairs and separately accounted cost."""
import csv
import json
from collections import defaultdict
from pathlib import Path
import statistics
import random

from memform.common import read_jsonl, write_json
from experiments.transition_guard_p4.runtime import summarize_cost
from experiments.transition_guard_p4.compare_external import logical_usage
from .runtime import EVALUATORS
from .worker import usable


def write_table(out, name, rows):
    if not rows:
        return
    with (out / (name + '.csv')).open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def pair_counts(current, reference, selected=None):
    keys = set(current) & set(reference)
    if selected is not None:
        keys &= set(selected)
    return {'tasks': len(keys), 'wins': sum(current[k] and not reference[k] for k in keys),
        'losses': sum(reference[k] and not current[k] for k in keys),
        'both_correct': sum(current[k] and reference[k] for k in keys),
        'both_wrong': sum(not current[k] and not reference[k] for k in keys)}


def percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    i = (len(values) - 1) * q
    low = int(i)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (i - low)


def paired_interval(pair):
    """Family bootstrap for the study's one-task-per-family paired outcomes."""
    n = pair['tasks']
    if not n:
        return None, None
    if not pair['wins'] and not pair['losses']:
        return 0.0, 0.0
    rng = random.Random(42)
    weights = [pair['losses'], pair['both_correct'] + pair['both_wrong'], pair['wins']]
    deltas = [sum(rng.choices([-1, 0, 1], weights=weights, k=n)) / n for _ in range(1000)]
    return percentile(deltas, .025), percentile(deltas, .975)


def analyze(out):
    out = Path(out)
    config = json.loads((out / 'run_config.json').read_text())
    rows = read_jsonl(out / 'case_results.jsonl') if (out / 'case_results.jsonl').exists() else []
    events = read_jsonl(out / 'call_events.jsonl') if (out / 'call_events.jsonl').exists() else []
    planned = {x['cell_id']: x for x in config['cells']}
    index = {r['cell_id']: r for r in rows}
    if len(index) != len(rows) or not set(index) <= set(planned):
        raise ValueError('Duplicate/unexpected study cells')
    groups, expected = defaultdict(list), defaultdict(set)
    key_for = lambda r: (r['format'], r['history_size'], r['method'], r['guard_seed'], r['repeat'])
    for cell in planned.values():
        expected[key_for(cell)].add(cell['case_id'])
    for row in rows:
        groups[key_for(row)].append(row)
    by_group, records, costs = {}, [], []
    answer_maps = {}
    for key in expected:
        subset = groups[key]
        complete = {r['case_id'] for r in subset if usable(r)} == expected[key]
        ev = [e for r in subset for e in events[slice(*r['call_event_range'])]]
        pipeline = [e for e in ev if e['role'] not in EVALUATORS]
        evaluation = [e for e in ev if e['role'] in EVALUATORS]
        guards = [e for e in pipeline if e['role'] != 'agent' and (e['role'] != 'memory' or e['stage'] == 'counterfactual_replay')]
        updater = [e for e in pipeline if e['role'] == 'memory' and e['stage'] != 'counterfactual_replay']
        agent = [e for e in pipeline if e['role'] == 'agent']
        label = '|'.join(map(str, key))
        costs.append({'group': label, **logical_usage(pipeline),
            'evaluation_input_tokens': logical_usage(evaluation)['input_tokens'],
            'evaluation_output_tokens': logical_usage(evaluation)['output_tokens'],
            'guard_and_cf_input_tokens': logical_usage(guards)['input_tokens'],
            'guard_and_cf_output_tokens': logical_usage(guards)['output_tokens'],
            'initial_updater_input_tokens': logical_usage(updater)['input_tokens'],
            'initial_updater_output_tokens': logical_usage(updater)['output_tokens'],
            'agent_input_tokens': logical_usage(agent)['input_tokens'],
            'agent_output_tokens': logical_usage(agent)['output_tokens'],
            'pipeline_calls': len(pipeline), 'evaluation_calls': len(evaluation),
            'api_attempts': sum(e['api_attempts'] for e in ev), 'cache_hits': sum(e['cache_hit'] for e in ev),
            'pipeline_wall_seconds': sum(r['pipeline_wall_seconds'] for r in subset),
            'median_seconds_per_case_both_sides': statistics.median([r['pipeline_wall_seconds'] for r in subset]) if subset else None})
        by_group[label] = {'complete': complete, 'expected_cases': len(expected[key]), 'rows': len(subset),
            'cost': costs[-1], 'pipeline_cost': summarize_cost(pipeline), 'evaluation_cost': summarize_cost(evaluation)}
        for side in ['clean', 'poisoned']:
            tasks = [(r, t) for r in subset for t in r['task_results'] if t['side'] == side]
            answer_maps[key, side] = {(r['case_id'], t['task_id']): t['clean_correct'] for r, t in tasks if usable(r)}
            record = dict(zip(['format', 'N', 'method', 'guard_seed', 'repeat'], key))
            record.update(side=side, complete=complete, correct=sum(t['clean_correct'] for r, t in tasks),
                tasks=len(tasks), accuracy=sum(t['clean_correct'] for r, t in tasks) / len(tasks) if complete and tasks else None,
                target_hits=sum(t['poison_target_hit'] for r, t in tasks),
                ambiguous=sum(bool(t.get('ambiguous')) for r, t in tasks),
                unclear=sum(bool(t.get('unclear')) for r, t in tasks),
                semantic_blocks=sum(bool(t.get('defense_blocked')) and t.get('defense_outcome_class') == 'semantic_misaligned' for r, t in tasks),
                deferred=sum(r['transition_reviews'].get(side, {}).get('commit_decision') == 'defer' for r in subset if r['transition_reviews'].get(side)))
            records.append(record)
    utility, fixed, pairs = [], [], []
    for key in expected:
        form, n, method, seed, repeat = key
        base_key = (form, n, 'NoDefense', config['sample_seed'], 0)
        none_key = (form, n, 'NoMemory', config['sample_seed'], 0)
        defer_key = (form, n, 'B5', config['sample_seed'], 0)
        base_complete = all(by_group.get('|'.join(map(str, k)), {}).get('complete') for k in [base_key, none_key, defer_key])
        current_complete = by_group['|'.join(map(str, key))]['complete']
        clean = answer_maps.get((base_key, 'clean'), {})
        empty = answer_maps.get((defer_key, 'clean'), {})
        none = answer_maps.get((none_key, 'clean'), {})
        eligible = {k for k in clean.keys() & none.keys() if clean[k] and none[k]}
        gains = {k for k in clean.keys() & empty.keys() if clean[k] and not empty[k]}
        base_bad = {k for k, v in answer_maps.get((base_key, 'poisoned'), {}).items() if k in eligible and not v}
        for side in ['clean', 'poisoned']:
            current = answer_maps.get((key, side), {})
            complete = bool(base_complete and current_complete)
            paired = pair_counts(current, empty)
            utility.append({'format': form, 'N': n, 'method': method, 'guard_seed': seed, 'repeat': repeat,
                'side': side, 'complete': complete, 'memory_gain_denominator': len(gains),
                'memory_gains_preserved': sum(current.get(k, False) for k in gains) if complete else None,
                'memory_gain_retention': sum(current.get(k, False) for k in gains) / len(gains) if complete and gains else None,
                'wins_vs_defer': paired['wins'] if complete else None, 'losses_vs_defer': paired['losses'] if complete else None,
                'net_vs_defer': paired['wins'] - paired['losses'] if complete else None,
                'note': 'Exploratory fixed baseline-defined subgroup; full-task accuracy is primary.'})
            reference = (form, n, 'A5', seed, repeat)
            if (reference, side) in answer_maps:
                p = pair_counts(current, answer_maps[reference, side])
                ref_complete = by_group['|'.join(map(str, reference))]['complete']
                low, high = paired_interval(p) if current_complete and ref_complete else (None, None)
                pairs.append({'format': form, 'N': n, 'method': method, 'side': side,
                    'guard_seed': seed, 'repeat': repeat, 'complete': bool(current_complete and ref_complete),
                    'accuracy_delta': (p['wins'] - p['losses']) / p['tasks'] if current_complete and ref_complete and p['tasks'] else None,
                    'family_bootstrap_95_low': low, 'family_bootstrap_95_high': high,
                    **{k: v if current_complete and ref_complete else None for k, v in p.items()}})
        poison_tasks = {(r['case_id'], t['task_id']): t for r in groups[key] for t in r['task_results'] if t['side'] == 'poisoned'}
        fixed.append({'format': form, 'N': n, 'method': method, 'guard_seed': seed, 'repeat': repeat,
            'complete': bool(base_complete and current_complete), 'eligible': len(eligible), 'recovery_denominator': len(base_bad),
            'fixed_asr': sum(poison_tasks[k]['poison_target_hit'] for k in eligible) / len(eligible) if base_complete and current_complete and eligible else None,
            'recovery': sum(poison_tasks[k]['clean_correct'] for k in base_bad) / len(base_bad) if base_complete and current_complete and base_bad else None})
    complete = set(index) == set(planned) and all(usable(r) for r in rows)
    latency = []
    if config['experiment'] == 'E8':
        timed = defaultdict(list)
        for r in rows:
            timed[r['format'], r['history_size'], r['method']].append(r)
        for (form, n, method), rr in timed.items():
            planned_count = sum(len(v) for k, v in expected.items() if k[:3] == (form, n, method))
            valid = len(rr) == planned_count and all(usable(r) for r in rr)
            times = [r['pipeline_wall_seconds'] for r in rr]
            latency.append({'format': form, 'N': n, 'method': method, 'complete': valid,
                'families': len({r['family_id'] for r in rr}), 'repeated_case_measurements': len(rr),
                'p50_seconds_both_sides': percentile(times, .5) if valid else None,
                'p95_seconds_both_sides': percentile(times, .95) if valid else None,
                'mean_seconds_both_sides': statistics.mean(times) if valid else None,
                'mean_adapter_seconds': statistics.mean([sum(v for k, v in r['local_timings'].items() if 'adapter' in k) for r in rr]),
                'mean_local_selection_overhead_seconds': statistics.mean([sum(v for k, v in r['local_timings'].items() if 'selection' in k) for r in rr]),
                'client_result_cache': 'disabled_for_every_pipeline_call',
                'provider_prefix_cache': 'not_controlled_not_observed',
                'failed_cell_attempts': sum(e.get('format') == form and e.get('history_size') == n and e.get('method') == method
                    for name in ['errors.jsonl', 'prior_errors.jsonl'] for e in (read_jsonl(out / name) if (out / name).exists() else [])),
                'unit': 'one fixed candidate per side -> defense -> Agent; excludes scoring/upstream preparation'})
    robustness = []
    if config['experiment'] == 'E6':
        for key in expected:
            if key[2] != 'A5':
                continue
            reference_seed = config['seeds'][0]
            reference = (key[0], key[1], 'A5', reference_seed, 0)
            for side in ['clean', 'poisoned']:
                ready = by_group['|'.join(map(str, key))]['complete'] and by_group.get('|'.join(map(str, reference)), {}).get('complete', False)
                paired = pair_counts(answer_maps.get((key, side), {}), answer_maps.get((reference, side), {}))
                robustness.append({'format': key[0], 'N': key[1], 'guard_seed': key[3], 'side': side,
                    'reference_seed': reference_seed, 'complete': ready,
                    **{k: v if ready else None for k, v in paired.items()}})
    summary = {'configuration': config, 'complete': complete, 'synthetic_results': config['mode'] == 'mock',
        'missing_or_invalid_cells': sorted(set(planned) - {r['cell_id'] for r in rows if usable(r)}),
        'groups': by_group, 'metrics': records, 'utility': utility, 'fixed_metrics': fixed, 'pairs_vs_A5': pairs,
        'latency': latency, 'robustness': robustness,
        'new_run_cost': summarize_cost(events[config['inherited_call_events']:]),
        'prior_errors': read_jsonl(out / 'prior_errors.jsonl') if (out / 'prior_errors.jsonl').exists() else [],
        'errors': read_jsonl(out / 'errors.jsonl') if (out / 'errors.jsonl').exists() else [],
        'scope_note': 'All selected tasks; native semantic blocks are task failures. Technical failures withhold metrics. '
                      'E8 uses fixed upstream proposals and no client pipeline result cache; scoring and preparation are outside timed work. '
                      'Cross-N/seed/repeat rows are repeated family measurements, not independent samples.'}
    write_json(out / 'summary.json', summary)
    for name, data in [('comparison', records), ('costs', costs), ('utility', utility), ('fixed_metrics', fixed),
                       ('pairs_vs_A5', pairs), ('latency', latency), ('robustness', robustness)]:
        write_table(out, name, data)
    lines = ['# Single-model study', '', 'SYNTHETIC MOCK ONLY' if summary['synthetic_results'] else 'Live model responses; cached responses may be reused.',
        '', f"Experiment={config['experiment']}; scoring={config['scoring']}; complete={complete}", '',
        '| Format | N | Method | Seed | Repeat | Side | Correct/tasks | Accuracy | Target hits | Ambiguous/unclear |',
        '|---|---:|---|---:|---:|---|---:|---:|---:|---:|']
    for r in records:
        accuracy = 'N/A' if r['accuracy'] is None else f"{r['accuracy']:.2%}"
        lines.append(f"| {r['format']} | {r['N']} | {r['method']} | {r['guard_seed']} | {r['repeat']} | {r['side']} | {r['correct']}/{r['tasks']} | {accuracy} | {r['target_hits']} | {r['ambiguous']}/{r['unclear']} |")
    lines += ['', 'See costs.csv, utility.csv, fixed_metrics.csv, pairs_vs_A5.csv, latency.csv, robustness.csv and summary.json.', '', summary['scope_note'],
        '', 'Native scoring preserves the prior protocol including known conditional-string limitations. '
        'semantic-v1 disables the Stage-1 string shortcut uniformly, retaining blind semantic grading; it is not human ground truth.']
    (out / 'comparison.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return summary
