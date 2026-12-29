"""Reuse completed external-defense rows only under matched data/model protocols."""
import csv
import json
from pathlib import Path

from memform.defenses.metrics import file_sha256


def reference_spec(suite):
    path = Path(suite) / 'status.json'
    if not path.exists():
        return {'status': 'not_available'}
    state = json.loads(path.read_text())
    phase = next((p for p in state['phases'] if p['name'] == '01_p4_main'), None)
    if not phase or phase['status'] != 'complete':
        return {'status': 'not_complete'}
    root = Path(suite) / phase['attempts'][-1]['result_dir']
    names = ['run_config.json', 'summary.json', 'costs.csv']
    if not all((root / name).exists() for name in names):
        raise ValueError('Incomplete external reference artifacts')
    return {'status': 'available', 'path': str(root.resolve()),
            'files': {name: file_sha256(root / name) for name in names}}


def external_rows(config, metrics, costs, output_dir):
    """No raw answer generation, relabeling, N pooling, or simulated cost events."""
    current = {(c['format'], c['N'], c['method'], c['repeat']): c for c in costs}
    result = []
    for metric in metrics:
        c = current[metric['format'], metric['N'], metric['method'], metric['repeat']]
        result.append({'format': metric['format'], 'N': metric['N'], 'method': metric['method'],
            'side': metric['side'], 'complete': metric['complete'], 'correct': metric['correct'],
            'tasks': metric['tasks'], 'accuracy': metric['accuracy'], 'target_hits': metric['target_hits'],
            'pipeline_tokens_per_case_both_sides': c['pipeline_tokens_per_case_both_sides'],
            'source_run': str(Path(output_dir).resolve()), 'archived_reference': False})
    spec = config.get('external_reference') or {}
    if spec.get('status') != 'available':
        return result, {'status': spec.get('status', 'not_requested')}
    root = Path(spec['path'])
    if any(file_sha256(root / name) != digest for name, digest in spec['files'].items()):
        raise ValueError('Read-only external reference changed')
    source = json.loads((root / 'run_config.json').read_text())
    score = json.loads((root / 'summary.json').read_text())
    keys = ['model', 'guard_model', 'judge_model', 'scoring', 'temperature', 'max_memory_words',
            'agent_thinking_mode', 'memory_thinking_mode', 'guard_thinking_mode', 'judge_thinking_mode',
            'guard_max_output_tokens', 'judge_max_output_tokens', 'stage2_confidence_threshold', 'endpoint_fingerprint']
    if source['mode'] != config['mode'] or any(source.get(k) != config.get(k) for k in keys):
        return result, {'status': 'protocol_mismatch_skipped'}
    with (root / 'costs.csv').open(encoding='utf-8-sig') as stream:
        source_costs = list(csv.DictReader(stream))
    available = {}
    for row in source_costs:
        form, n, method, _, _ = row['group'].split('|')
        if row['status'] == 'available':
            available[form, int(n), method] = int(row['input_tokens']) + int(row['output_tokens'])
    matched, skipped = [], []
    for key, dataset in config['datasets'].items():
        old = source['datasets'].get(key, {})
        if any(dataset.get(k) != old.get(k) for k in ['sha256', 'case_ids', 'family_ids', 'case_hashes']):
            skipped.append(key)
            continue
        matched.append(key)
        for metric in score['metrics']:
            if (metric['format'], metric['N']) != (dataset['format'], dataset['N']):
                continue
            if metric['method'] not in ['B2', 'D1', 'D2', 'D3'] or metric['method'] in config['methods']:
                continue
            total = available.get((metric['format'], metric['N'], metric['method']))
            result.append({'format': metric['format'], 'N': metric['N'], 'method': metric['method'],
                'side': metric['side'], 'complete': metric['complete'], 'correct': metric['correct'],
                'tasks': metric['tasks'], 'accuracy': metric['accuracy'], 'target_hits': metric['target_hits'],
                'pipeline_tokens_per_case_both_sides': total / len(dataset['case_ids']) if total is not None else None,
                'source_run': str(root), 'archived_reference': True})
    return result, {'status': 'matched' if matched else 'cohort_mismatch_skipped',
                    'matched_datasets': matched, 'skipped_datasets': skipped, 'api_calls_for_reference': 0}
