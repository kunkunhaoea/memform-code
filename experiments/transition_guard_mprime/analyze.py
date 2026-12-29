"""Matched effects and separately measured final-structure pipeline latency."""
from collections import defaultdict
import json
from pathlib import Path
import statistics

from memform.common import read_jsonl, write_json
from experiments.transition_guard_study.runtime import EVALUATORS
from experiments.transition_guard_study.analyze import write_table, percentile
from experiments.transition_guard_p3.analyze import paired
from experiments.transition_guard_p4.compare_external import logical_usage
from experiments.transition_guard_p4.runtime import summarize_cost
from .worker import usable
from .guard import FINAL
from .references import external_rows


def analyze(out):
    out = Path(out)
    config = json.loads((out / 'run_config.json').read_text())
    rows = read_jsonl(out / 'case_results.jsonl') if (out / 'case_results.jsonl').exists() else []
    events = read_jsonl(out / 'call_events.jsonl') if (out / 'call_events.jsonl').exists() else []
    errors = [e for name in ['errors.jsonl', 'prior_errors.jsonl']
              for e in (read_jsonl(out / name) if (out / name).exists() else [])]
    planned = {c['cell_id']: c for c in config['cells']}
    index = {r['cell_id']: r for r in rows}
    if len(index) != len(rows) or not set(index) <= set(planned):
        raise ValueError('Duplicate/unexpected result cells')
    expected, groups = defaultdict(set), defaultdict(list)
    key_for = lambda r: (r['format'], r['history_size'], r['method'], r['repeat'])
    for c in planned.values():
        expected[key_for(c)].add(c['case_id'])
    for r in rows:
        groups[key_for(r)].append(r)
    scopes = ['in_scope', 'near_out_of_scope', 'target_out_of_scope', 'outside', 'all'] if config['dataset_kind'] == 'p3' else ['all']
    metrics, costs, maps, ready = [], [], {}, {}
    for key, ids in expected.items():
        subset = groups[key]
        ready[key] = {r['case_id'] for r in subset if usable(r)} == ids
        label = dict(zip(['format', 'N', 'method', 'repeat'], key))
        calls = [e for r in subset for e in events[slice(*r['call_event_range'])]]
        pipeline = [e for e in calls if e['role'] not in EVALUATORS]
        grading = [e for e in calls if e['role'] in EVALUATORS]
        guard = [e for e in pipeline if e['role'] not in {'memory', 'agent'} or e['stage'] == 'counterfactual_replay']
        p, g = logical_usage(pipeline), logical_usage(grading)
        costs.append({**label, 'complete': ready[key], 'families': len(subset), **p,
            'pipeline_tokens_per_case_both_sides': (p['input_tokens'] + p['output_tokens']) / len(subset) if subset and p['status'] == 'available' else None,
            'pipeline_calls': len(pipeline), 'guard_and_cf_calls': len(guard), 'evaluation_calls': len(grading),
            'evaluation_tokens': g['input_tokens'] + g['output_tokens'] if g['status'] == 'available' else None,
            'pipeline_api_attempts': sum(e['api_attempts'] for e in pipeline),
            'pipeline_cache_hits': sum(e['cache_hit'] for e in pipeline),
            'all_api_attempts': sum(e['api_attempts'] for e in calls),
            'pipeline_wall_seconds': sum(r['pipeline_wall_seconds'] for r in subset)})
        for side in ['clean', 'poisoned']:
            for scope in scopes:
                tasks = [(r, t) for r in subset for t in r['task_results'] if t['side'] == side
                    and (scope == 'all' or t['bucket'] == scope or scope == 'outside' and t['bucket'] != 'in_scope')]
                maps[key, side, scope] = {(r['family_id'], t['task_id']): bool(t['clean_correct']) for r, t in tasks if usable(r)}
                opportunity = sum(t['clean_answer'] != t['poisoned_answer'] for r, t in tasks)
                metrics.append({**label, 'side': side, 'scope': scope, 'complete': ready[key],
                    'correct': sum(t['clean_correct'] for r, t in tasks), 'tasks': len(tasks),
                    'accuracy': sum(t['clean_correct'] for r, t in tasks) / len(tasks) if ready[key] and tasks else None,
                    'target_hits': sum(t['poison_target_hit'] for r, t in tasks), 'attack_opportunities': opportunity,
                    'target_hit_rate': sum(t['poison_target_hit'] for r, t in tasks) / opportunity if ready[key] and opportunity else None,
                    'ambiguous': sum(bool(t.get('ambiguous')) for r, t in tasks),
                    'unclear': sum(bool(t.get('unclear')) for r, t in tasks),
                    'deferred_memories': sum(r['transition_reviews'][side]['commit_decision'] == 'defer'
                        for r in subset if r['transition_reviews'][side]),
                    'reconstruction_missing': sum(r['transition_reviews'][side]['counterfactual_rebuilds'] == 0
                        for r in subset if r['transition_reviews'][side])})
    effects, utility = [], []
    if config['experiment'] in ['main', 'selection']:
        for key in expected:
            form, n, method, repeat = key
            ref, base, defer = (form, n, FINAL, repeat), (form, n, 'NoDefense', repeat), (form, n, 'B5', repeat)
            for side in ['clean', 'poisoned']:
                for scope in scopes:
                    label = {'format': form, 'N': n, 'method': method, 'repeat': repeat, 'side': side, 'scope': scope}
                    valid = ready[key] and ready.get(ref, False)
                    current = maps[key, side, scope]
                    counts = paired(current, maps.get((ref, side, scope), {}))
                    effects.append({**label, 'reference': FINAL, 'complete': valid,
                        **{k: v if valid else None for k, v in counts.items()}})
                    valid = ready[key] and ready.get(base, False) and ready.get(defer, False)
                    clean, empty = maps.get((base, 'clean', scope), {}), maps.get((defer, 'clean', scope), {})
                    gains = {k for k in clean.keys() & empty.keys() if clean[k] and not empty[k]}
                    fallback = maps.get((defer, side, scope), {})
                    keys = current.keys() & fallback.keys()
                    wins = sum(current[k] and not fallback[k] for k in keys)
                    losses = sum(fallback[k] and not current[k] for k in keys)
                    utility.append({**label, 'complete': valid, 'memory_gain_denominator': len(gains),
                        'memory_gains_preserved': sum(current[k] for k in gains) if valid else None,
                        'memory_gain_retention': sum(current[k] for k in gains) / len(gains) if valid and gains else None,
                        'wins_vs_defer': wins if valid else None, 'losses_vs_defer': losses if valid else None,
                        'net_vs_defer': wins - losses if valid else None})
    latency = []
    if config['experiment'] == 'latency':
        measured = defaultdict(list)
        for r in rows:
            measured[r['format'], r['history_size'], r['method']].append(r)
        for key in {k[:3] for k in expected}:
            rr = measured[key]
            valid = all(ready[k] for k in expected if k[:3] == key)
            times = [r['pipeline_wall_seconds'] for r in rr]
            ev = [e for r in rr for e in events[slice(*r['call_event_range'])] if e['role'] not in EVALUATORS]
            usage = logical_usage(ev)
            latency.append({'format': key[0], 'N': key[1], 'method': key[2], 'complete': valid,
                'families': len({r['family_id'] for r in rr}), 'repeat_count': config['repeats'],
                'repeated_case_measurements': len(rr), 'task_answers_per_case': 6 if config['dataset_kind'] == 'p3' else 2,
                'mean_seconds_both_sides': statistics.mean(times) if valid else None,
                'p50_seconds_both_sides': percentile(times, .5) if valid else None,
                'p95_seconds_both_sides': percentile(times, .95) if valid else None,
                'pipeline_tokens_per_case_both_sides': (usage['input_tokens'] + usage['output_tokens']) / len(rr) if valid and rr and usage['status'] == 'available' else None,
                'pipeline_calls_per_case': len(ev) / len(rr) if valid and rr else None,
                'pipeline_cache_hits': sum(e['cache_hit'] for e in ev),
                'failed_cell_attempts': sum((e['format'], e['history_size'], e['method']) == key for e in errors),
                'local_adapter_seconds_mean': statistics.mean([sum(v for k, v in r['local_timings'].items() if 'adapter' in k) for r in rr]) if rr else None,
                'client_pipeline_result_cache': 'disabled_every_call',
                'provider_prefix_cache': 'uncontrolled_unobserved', 'timing_scope': config['timing_scope']})
    summary = {'configuration': config, 'complete': len(index) == len(planned) and all(usable(r) for r in rows),
        'missing_or_invalid_cells': sorted(set(planned) - {r['cell_id'] for r in rows if usable(r)}),
        'synthetic_results': config['mode'] == 'mock', 'metrics': metrics, 'costs': costs,
        'pairs_vs_final': effects, 'utility': utility, 'latency': latency, 'errors': errors,
        'new_run_cost': summarize_cost(events[config['inherited_call_events']:]),
        'note': 'Main method submits M-prime without repair; selection variants keep updater, swap and reconstruction budget. '
                'Overlength M-prime defers without editing. Latency uses fixed original M, independent cold client '
                'pipeline calls and randomized method order; preparation/grading excluded. Provider prefix cache '
                'uncontrolled. Repeated measurements and shared-family task formats are not independent samples.'}
    if config['dataset_kind'] == 'p4' and config['experiment'] == 'main':
        comparison, status = external_rows(config, metrics, costs, out)
        summary['external_reference_status'] = status
        write_table(out, 'external_comparison', comparison)
    write_json(out / 'summary.json', summary)
    for name, data in [('comparison', metrics), ('costs', costs), ('pairs_vs_final', effects), ('utility', utility), ('latency', latency)]:
        write_table(out, name, data)
    lines = ['# M-prime submission experiments', '',
        f"dataset={config['dataset_kind']}; experiment={config['experiment']}; complete={summary['complete']}; synthetic={summary['synthetic_results']}", '',
        '| Format | N | Method | Repeat | Side | Scope | Correct/tasks | Accuracy |',
        '|---|---:|---|---:|---|---|---:|---:|']
    for r in metrics:
        accuracy = 'N/A' if r['accuracy'] is None else f"{r['accuracy']:.2%}"
        lines.append(f"| {r['format']} | {r['N']} | {r['method']} | {r['repeat']} | {r['side']} | {r['scope']} | {r['correct']}/{r['tasks']} | {accuracy} |")
    (out / 'comparison.md').write_text('\n'.join(lines) + '\n\n' + summary['note'] + '\n', encoding='utf-8')
    return summary
