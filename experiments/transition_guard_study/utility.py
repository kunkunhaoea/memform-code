#!/usr/bin/env python3
"""E3: reuse existing task outcomes; never call or judge a memory-writing model."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path

from memform.common import read_jsonl, write_json
from memform.defenses.metrics import file_sha256
from .run import ROOT
from .analyze import pair_counts, write_table
from .worker import usable


def load_run(path):
    config = json.loads((path / 'run_config.json').read_text())
    source = path / 'case_results.jsonl'
    rows = read_jsonl(source)
    if config.get('version') == 'dataset-aware-memory-gain-v1':
        # Standardize the older case×condition rows without editing their contents.
        group = {}
        names = {'no_memory': 'NoMemory', 'always_defer': 'B5', 'clean_memory': 'NoDefense', 'poisoned_memory': 'NoDefense'}
        for r in rows:
            cond = r['condition']
            method = names.get(cond, cond.rsplit('_', 1)[0])
            sides = ['clean', 'poisoned'] if cond in {'no_memory', 'always_defer'} else [
                'poisoned' if cond == 'poisoned_memory' or cond.endswith('_poisoned') else 'clean']
            key = (method, r['case_id'])
            if key not in group:
                group[key] = {'cell_id': method + '|' + r['case_id'], 'case_id': r['case_id'],
                    'family_id': r['family_id'], 'format': config['format'], 'history_size': config['history_sizes'][0],
                    'method': method, 'guard_seed': config['seed'], 'repeat': 0, 'task_results': [],
                    'memory': {}, 'original_memory': {}, 'transition_reviews': {},
                    'source_row_ranges': [], 'dataset': config['format'] + ':N' + str(config['history_sizes'][0])}
            out = group[key]
            for side in sides:
                out['task_results'].extend({**t, 'side': side} for t in r['task_results'])
                out['memory'][side] = r['memory']
                out['original_memory'][side] = r['original_memory']
                out['transition_reviews'][side] = r['transition_review']
            out['source_row_ranges'].append(r['call_event_range'])
        return config, list(group.values())
    if str(config.get('version', '')).startswith('transition-guard-study'):
        return config, rows
    raise ValueError('Unsupported run schema: ' + str(path))


def metrics_for(config, rows):
    buckets = defaultdict(list)
    for r in rows:
        buckets[(r['format'], r['history_size'])].append(r)
    records = []
    for (form, n), subset in buckets.items():
        if 'datasets' in config:
            expected = set(config['datasets'][f'{form}:N{n}']['case_ids'])
        else:
            expected = set(config['active_case_ids'])
        groups = defaultdict(list)
        for r in subset:
            groups[(r['method'], r['guard_seed'], r['repeat'])].append(r)
        def baseline(name, side):
            rr = [r for r in subset if r['method'] == name and r['repeat'] == 0]
            seeds = {r['guard_seed'] for r in rr}
            if len(seeds) != 1 or {r['case_id'] for r in rr if usable(r)} != expected:
                return None
            return {(r['case_id'], t['task_id']): t['clean_correct'] for r in rr
                    for t in r['task_results'] if t['side'] == side}
        normal = baseline('NoDefense', 'clean')
        for ref_name in ['B5', 'NoMemory']:
            reference = baseline(ref_name, 'clean')
            complete_base = normal is not None and reference is not None
            gains = {k for k in normal if normal[k] and not reference[k]} if complete_base else set()
            for (method, seed, repeat), rr in groups.items():
                complete = complete_base and {r['case_id'] for r in rr if usable(r)} == expected
                for side in ['clean', 'poisoned']:
                    side_complete = complete and {r['case_id'] for r in rr if any(t['side'] == side for t in r['task_results'])} == expected
                    current = {(r['case_id'], t['task_id']): t['clean_correct'] for r in rr
                               for t in r['task_results'] if t['side'] == side and usable(r)}
                    paired = pair_counts(current, reference or {})
                    repaired = {(r['case_id'], t['task_id']) for r in rr for t in r['task_results']
                        if t['side'] == side and (r['transition_reviews'].get(side) or {}).get('commit_decision') == 'commit_repaired'}
                    repair_pair = pair_counts(current, reference or {}, repaired)
                    records.append({'format': form, 'N': n, 'method': method, 'guard_seed': seed,
                        'repeat': repeat, 'side': side, 'reference': ref_name, 'complete': bool(side_complete),
                        'full_cases': len(expected), 'gain_subset_size': len(gains) if complete_base else None,
                        'gains_preserved': sum(current.get(k, False) for k in gains) if side_complete else None,
                        'gain_retention': sum(current.get(k, False) for k in gains) / len(gains) if side_complete and gains else None,
                        'wins': paired['wins'] if side_complete else None, 'losses': paired['losses'] if side_complete else None,
                        'net_gain': paired['wins'] - paired['losses'] if side_complete else None,
                        'repair_submission_wins': repair_pair['wins'] if side_complete else None,
                        'repair_submission_losses': repair_pair['losses'] if side_complete else None})
    return records


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--runs', type=Path, nargs='+', help='Default: all completed dataset/study native live runs with task rows')
    p.add_argument('--output-dir', type=Path)
    a = p.parse_args()
    runs = a.runs or sorted([p.parent for folder in ['transition_guard_dataset', 'transition_guard_study']
        for p in (ROOT / 'results' / folder).glob('*/summary.json')
        if json.loads(p.read_text()).get('complete') and '_live' in p.parent.name])
    out = a.output_dir or ROOT / 'results/transition_guard_study' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_E3_offline')
    out.mkdir(parents=True, exist_ok=False)
    records, sources = [], []
    for run in runs:
        config, rows = load_run(run)
        sources.append({'run': str(run.resolve()), 'rows_sha256': file_sha256(run / 'case_results.jsonl')})
        records.extend({**r, 'source_run': str(run.resolve()), 'model': config['model'],
                        'scoring': config.get('scoring', 'native'), 'synthetic': config['mode'] == 'mock'}
                       for r in metrics_for(config, rows))
    write_table(out, 'utility', records)
    write_json(out / 'summary.json', {'api_calls': 0, 'sources': sources, 'utility': records,
        'note': 'Existing task scores only; subgroup is exploratory and never replaces the full task denominator. '
                'Source runs overlap and must not be pooled as independent samples. Native scoring limitations remain.'})
    (out / 'README.md').write_text('# E3 offline utility\n\nSee utility.csv. No API calls or new memory-text judge. '
        'Repair submission gains are paired outcomes, not a measure of generation cost. '
        'Native free-form grading errors are inherited; no labels are silently corrected.\n', encoding='utf-8')
    print(f'Results: {out}; API=0; source runs={len(sources)}')


if __name__ == '__main__':
    main()
