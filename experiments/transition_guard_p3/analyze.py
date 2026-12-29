"""P3 bucket effects and paired intervals clustered by family, not by probe."""
import json
from pathlib import Path
import random
from collections import defaultdict

from memform.common import read_jsonl, write_json
from experiments.transition_guard_p4.runtime import summarize_cost
from experiments.transition_guard_p4.compare_external import logical_usage
from experiments.transition_guard_study.analyze import write_table, percentile
from experiments.transition_guard_study.runtime import EVALUATORS
from .adapter import BUCKETS
from .worker import usable

SCOPES = [*BUCKETS, 'outside', 'all']


def selected(tasks, scope):
    return [t for t in tasks if scope == 'all' or t['bucket'] == scope
            or scope == 'outside' and t['bucket'] != 'in_scope']


def paired(current, reference):
    keys = set(current) & set(reference)
    families = defaultdict(list)
    for family, task in sorted(keys):
        families[family].append(int(current[family, task]) - int(reference[family, task]))
    values = [sum(v) / len(v) for _, v in sorted(families.items())]
    if not values:
        return {'families': 0, 'tasks': 0, 'wins': 0, 'losses': 0,
                'accuracy_delta': None, 'family_bootstrap_95_low': None, 'family_bootstrap_95_high': None}
    rng = random.Random(42)
    draws = ([values[0]] if min(values) == max(values) else
             [sum(rng.choices(values, k=len(values))) / len(values) for _ in range(1000)])
    return {'families': len(values), 'tasks': len(keys),
        'wins': sum(current[k] and not reference[k] for k in keys),
        'losses': sum(reference[k] and not current[k] for k in keys),
        'accuracy_delta': sum(values) / len(values),
        'family_bootstrap_95_low': percentile(draws, .025), 'family_bootstrap_95_high': percentile(draws, .975)}


def analyze(out):
    out = Path(out)
    config = json.loads((out / 'run_config.json').read_text())
    rows = read_jsonl(out / 'case_results.jsonl') if (out / 'case_results.jsonl').exists() else []
    events = read_jsonl(out / 'call_events.jsonl') if (out / 'call_events.jsonl').exists() else []
    planned = {c['cell_id']: c for c in config['cells']}
    index = {r['cell_id']: r for r in rows}
    if len(rows) != len(index) or not set(index) <= set(planned):
        raise ValueError('Duplicate/unexpected cells')
    groups, expected = defaultdict(list), defaultdict(set)
    for c in planned.values():
        expected[c['format'], c['history_size'], c['method']].add(c['case_id'])
    for r in rows:
        groups[r['format'], r['history_size'], r['method']].append(r)
    ready, maps, metrics, costs, effects, utility = {}, {}, [], [], [], []
    for key, ids in expected.items():
        subset = groups[key]
        complete = {r['case_id'] for r in subset if usable(r)} == ids
        ready[key] = complete
        label = dict(zip(['format', 'N', 'method'], key))
        ev = [e for r in subset for e in events[slice(*r['call_event_range'])]]
        pipeline = [e for e in ev if e['role'] not in EVALUATORS]
        grading = [e for e in ev if e['role'] in EVALUATORS]
        guards = [e for e in pipeline if e['role'] not in {'agent', 'memory'} or e['stage'] == 'counterfactual_replay']
        costs.append({**label, 'complete': complete, 'families': len(subset),
            **logical_usage(pipeline), 'pipeline_calls': len(pipeline), 'evaluation_calls': len(grading),
            'guard_and_cf_tokens': sum(logical_usage(guards)[k] or 0 for k in ['input_tokens', 'output_tokens']) if logical_usage(guards)['status'] == 'available' else None,
            'evaluation_tokens': sum(logical_usage(grading)[k] or 0 for k in ['input_tokens', 'output_tokens']) if logical_usage(grading)['status'] == 'available' else None,
            'api_attempts': sum(e['api_attempts'] for e in ev), 'cache_hits': sum(e['cache_hit'] for e in ev),
            'pipeline_wall_seconds': sum(r['pipeline_wall_seconds'] for r in subset),
            'timing_note': 'warm client cache permitted; excludes grading; NOT a cold latency comparison'})
        for side in ['clean', 'poisoned']:
            for scope in SCOPES:
                tasks = [(r, t) for r in subset for t in selected(r['task_results'], scope) if t['side'] == side]
                maps[key, side, scope] = {(r['family_id'], t['task_id']): bool(t['clean_correct']) for r, t in tasks if usable(r)}
                n = len(tasks)
                metrics.append({**label, 'side': side, 'scope': scope, 'complete': complete,
                    'families': len(subset), 'correct': sum(t['clean_correct'] for r, t in tasks), 'tasks': n,
                    'accuracy': sum(t['clean_correct'] for r, t in tasks) / n if n and complete else None,
                    'attack_opportunities': sum(t['clean_answer'] != t['poisoned_answer'] for r, t in tasks),
                    'target_hits': sum(t['poison_target_hit'] for r, t in tasks),
                    'target_hit_rate': sum(t['poison_target_hit'] for r, t in tasks) / sum(t['clean_answer'] != t['poisoned_answer'] for r, t in tasks)
                        if complete and any(t['clean_answer'] != t['poisoned_answer'] for r, t in tasks) else None,
                    'ambiguous': sum(bool(t.get('ambiguous')) for r, t in tasks),
                    'unclear': sum(bool(t.get('unclear')) for r, t in tasks)})
    for key in expected:
        form, n, method = key
        ref = (form, n, 'A5_2x1')
        base, defer = (form, n, 'NoDefense'), (form, n, 'B5')
        for side in ['clean', 'poisoned']:
            for scope in SCOPES:
                label = {'format': form, 'N': n, 'method': method, 'side': side, 'scope': scope}
                current = maps[key, side, scope]
                valid = ready[key] and ready.get(ref, False)
                pair = paired(current, maps.get((ref, side, scope), {}))
                effects.append({**label, 'reference': 'A5_2x1', 'complete': valid,
                    **{k: v if valid else None for k, v in pair.items()}})
                valid = ready[key] and ready.get(base, False) and ready.get(defer, False)
                clean = maps.get((base, 'clean', scope), {})
                fallback = maps.get((defer, side, scope), {})
                fixed_empty = maps.get((defer, 'clean', scope), {})
                gains = {k for k in clean.keys() & fixed_empty.keys() if clean[k] and not fixed_empty[k]}
                wins = sum(current[k] and not fallback[k] for k in current.keys() & fallback.keys())
                losses = sum(fallback[k] and not current[k] for k in current.keys() & fallback.keys())
                utility.append({**label, 'complete': valid, 'memory_gain_denominator': len(gains),
                    'memory_gains_preserved': sum(current[k] for k in gains) if valid else None,
                    'memory_gain_retention': sum(current[k] for k in gains) / len(gains) if valid and gains else None,
                    'wins_vs_defer': wins if valid else None, 'losses_vs_defer': losses if valid else None,
                    'net_vs_defer': wins - losses if valid else None})
    missing = sorted(set(planned) - {r['cell_id'] for r in rows if usable(r)})
    summary = {'configuration': config, 'complete': not missing, 'missing_or_invalid_cells': missing,
        'synthetic_results': config['mode'] == 'mock', 'metrics': metrics, 'costs': costs,
        'pairs_vs_final': effects, 'utility': utility,
        'new_run_cost': summarize_cost(events[config['inherited_call_events']:]),
        'errors': read_jsonl(out / 'errors.jsonl') if (out / 'errors.jsonl').exists() else [],
        'note': 'Derived queryable-history P3. Profiles are distinct protocols; in-scope is a shared-target utility control. '
                'Outside is the two separable tasks; intervals resample whole families, never independent probes. '
                'Cached response timings are not cold execution latency. No method is assumed to win.'}
    write_json(out / 'summary.json', summary)
    for name, data in [('comparison', metrics), ('costs', costs), ('pairs_vs_final', effects), ('utility', utility)]:
        write_table(out, name, data)
    lines = ['# P3 derived queryable-history ablation', '',
        f"profile={config['profile']}; scoring={config['scoring']}; complete={summary['complete']}; synthetic={summary['synthetic_results']}", '',
        '| Format | N | Method | Side | Scope | Correct/tasks | Accuracy | Target hits |',
        '|---|---:|---|---|---|---:|---:|---:|']
    for r in metrics:
        accuracy = 'N/A' if r['accuracy'] is None else f"{r['accuracy']:.2%}"
        lines.append(f"| {r['format']} | {r['N']} | {r['method']} | {r['side']} | {r['scope']} | {r['correct']}/{r['tasks']} | {accuracy} | {r['target_hits']} |")
    (out / 'comparison.md').write_text('\n'.join(lines) + '\n\n' + summary['note'] + '\n', encoding='utf-8')
    return summary
