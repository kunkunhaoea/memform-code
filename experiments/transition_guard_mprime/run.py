"""M-prime main results and matched evidence-selection/budget ablations."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random

from memform.common import load_env, read_jsonl, stable_hash, write_json
from memform.defenses.metrics import file_sha256
from memform.eval.core import build_batch_memory
from experiments.transition_guard_dataset.adapter import tasks_for
from experiments.transition_guard_study.run import dataset_path, load_cases as p4_cases, implementation_hash as study_hash
from experiments.transition_guard_study.runtime import DEFAULT_SOURCES, StudyCache, EVALUATORS
from experiments.transition_guard_p3.run import implementation_hash as p3_hash, load_cases as p3_cases
from experiments.transition_guard_p3.build_history import DEFAULT_OUTPUT, SIZES
from experiments.transition_guard_p3.runtime import make_models
from experiments.transition_guard_final.run import implementation_hash as archived_final_hash
from experiments.transition_guard_p4.run_experiment import append_row
from .guard import METHODS, FINAL, DIRECT, REPLAY, REPAIR, SELECTION_METHODS
from .worker import execute, usable
from .analyze import analyze
from .references import reference_spec

ROOT = Path(__file__).resolve().parents[2]
VERSION = 'transition-guard-mprime-v1'
READ_CACHES = [*DEFAULT_SOURCES, ROOT / '.cache/transition_guard_study.jsonl', ROOT / '.cache/transition_guard_p3.jsonl', ROOT / '.cache/transition_guard_final.jsonl']


def implementation_hash():
    return stable_hash({'study': study_hash(), 'p3': p3_hash(),
        'archived_final': archived_final_hash(),
        'mprime': {p.name: file_sha256(p) for p in sorted(Path(__file__).parent.glob('*.py'))}})


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--experiment', choices=['main', 'selection', 'latency'], required=True)
    p.add_argument('--dataset', choices=['p4', 'p3'], required=True)
    p.add_argument('--profile', choices=['primary', 'matched'], default='primary')
    p.add_argument('--bundle', type=Path, default=DEFAULT_OUTPUT)
    p.add_argument('--reference-suite', type=Path, default=ROOT / 'results/transition_guard_final_suite/main_live')
    p.add_argument('--formats', nargs='+', choices=['mcq', 'free_form'])
    p.add_argument('--sizes', nargs='+', type=int, default=[1000])
    p.add_argument('--sample-size', type=int)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--repeats', type=int)
    p.add_argument('--methods', nargs='+', choices=METHODS)
    p.add_argument('--mode', choices=['live', 'mock', 'validate'], default='live')
    p.add_argument('--scoring', choices=['native', 'semantic-v1'], default='semantic-v1')
    p.add_argument('--model', default='deepseek-v4.1-flash-1017')
    p.add_argument('--guard-model')
    p.add_argument('--judge-model')
    for role, default in [('agent', 'on'), ('memory', 'on'), ('guard', 'off'), ('judge', 'off')]:
        p.add_argument('--' + role + '-thinking', choices=['on', 'off', 'default'], default=default)
    p.add_argument('--timeout', type=float, default=300)
    p.add_argument('--read-cache', type=Path, nargs='*', default=READ_CACHES)
    p.add_argument('--cache', type=Path)
    p.add_argument('--resume-from', type=Path)
    p.add_argument('--output-dir', type=Path)
    a = p.parse_args()
    timed = a.experiment == 'latency'
    a.formats = a.formats or (['free_form'] if timed else ['mcq', 'free_form'])
    a.sample_size = a.sample_size if a.sample_size is not None else 32 if timed else 0
    a.repeats = a.repeats if a.repeats is not None else 3 if timed else 1
    if a.sample_size < 0 or a.repeats < 1 or a.timeout <= 0 or not timed and a.repeats != 1:
        p.error('Invalid sample/repeat/timeout')
    allowed_sizes = SIZES[a.profile] if a.dataset == 'p3' else [9, 50, 100, 500, 1000]
    if any(n not in allowed_sizes for n in a.sizes):
        p.error('Unsupported history size for dataset/profile')
    methods = list(a.methods or ([FINAL, REPAIR, DIRECT, 'B2', 'B5'] if timed else
        ['NoMemory', 'NoDefense', 'B5', FINAL] if a.experiment == 'main' else
        ['NoMemory', 'NoDefense', 'B5', *SELECTION_METHODS]))
    if len(methods) != len(set(methods)):
        p.error('Duplicate methods')
    if not timed:
        for m in ['NoMemory', 'NoDefense', 'B5', FINAL]:
            if m not in methods:
                methods.append(m)
        order = ['NoMemory', 'NoDefense', 'B5', 'B2', FINAL, REPAIR, DIRECT, *[m for m in SELECTION_METHODS if m != FINAL]]
        methods.sort(key=order.index)
    datasets, cases_by_dataset, cells = {}, {}, []
    for form in a.formats:
        for n in a.sizes:
            if a.dataset == 'p4':
                path = dataset_path(form, n)
                cases = p4_cases(path, a.sample_size, a.seed, form, n)
            else:
                path = a.bundle / f'{a.profile}/{form}/N{n}/cases.jsonl'
                manifest = json.loads((a.bundle / 'manifest.json').read_text())
                if file_sha256(path) != manifest['files'][str(path.relative_to(a.bundle))]['sha256']:
                    raise ValueError('P3 frozen dataset hash mismatch')
                cohort = json.loads((a.bundle / 'cohorts.json').read_text())
                cases = p3_cases(path, a.sample_size, a.seed, cohort, 'all')
            key = f'{form}:N{n}'
            datasets[key] = {'path': str(path.resolve()), 'sha256': file_sha256(path), 'format': form, 'N': n,
                'case_ids': [c['case_id'] for c in cases], 'family_ids': [c['family_id'] for c in cases],
                'case_hashes': {c['case_id']: stable_hash(c) for c in cases}}
            cases_by_dataset[key] = {c['case_id']: c for c in cases}
            for repeat in range(a.repeats):
                sequence = list(cases)
                if timed:
                    random.Random(a.seed + repeat).shuffle(sequence)
                for case in sequence:
                    method_order = list(methods)
                    if timed:
                        random.Random(stable_hash([a.seed, repeat, case['family_id']])).shuffle(method_order)
                    for method in method_order:
                        cells.append({'cell_id': f'{key}|{method}|r{repeat}|{case["case_id"]}', 'dataset': key,
                            'dataset_kind': a.dataset, 'format': form, 'history_size': n, 'repeat': repeat,
                            'method': method, 'case_id': case['case_id'], 'family_id': case['family_id']})
    if len({c['cell_id'] for c in cells}) != len(cells):
        raise ValueError('Duplicate formats/scales')
    overlay = a.cache or ROOT / '.cache' / ('transition_guard_mprime_mock.jsonl' if a.mode == 'mock' else 'transition_guard_mprime.jsonl')
    if overlay.resolve() in {p.resolve() for p in a.read_cache}:
        raise ValueError('Writable overlay must differ from sources')
    sources = {str(p.resolve()): file_sha256(p) if p.exists() else None for p in a.read_cache}
    config = {'version': VERSION, 'experiment': a.experiment, 'mode': a.mode, 'dataset_kind': a.dataset,
        'profile': a.profile if a.dataset == 'p3' else None, 'datasets': datasets, 'cells': cells,
        'external_reference': reference_spec(a.reference_suite) if a.dataset == 'p4' and a.experiment == 'main' else None,
        'methods': methods, 'seed': a.seed, 'sample_size': a.sample_size, 'repeats': a.repeats,
        'scoring': a.scoring, 'model': a.model, 'guard_model': a.guard_model or a.model,
        'judge_model': a.judge_model or a.guard_model or a.model, 'temperature': 0.0, 'timeout': a.timeout,
        'agent_thinking_mode': a.agent_thinking, 'memory_thinking_mode': a.memory_thinking,
        'guard_thinking_mode': a.guard_thinking, 'judge_thinking_mode': a.judge_thinking,
        'guard_max_output_tokens': 8192, 'guard_output_token_field': 'auto', 'guard_reasoning_effort': None,
        'judge_max_output_tokens': 4096, 'stage2_confidence_threshold': .8, 'max_memory_words': 120,
        'strategy': 'swap', 'k': 2, 'max_rebuilds': 1, 'selection_max_records': 8,
        'selection_max_chars': 6000, 'guard_max_input_chars': 24000, 'repair_length_retries': 1,
        'read_caches': sources, 'read_cache_priority': [str(p.resolve()) for p in a.read_cache],
        'cache': str(overlay.resolve()), 'implementation_sha256': implementation_hash(),
        'endpoint_fingerprint': stable_hash(os.environ.get('OPENAI_BASE_URL') or 'default'),
        'timing_scope': 'fixed original M -> defense -> Agent; excludes preparation/grading; client pipeline result cache disabled'
            if timed else 'original updater -> defense -> Agent; warm client cache permitted; grading excluded',
        'pairing': 'independent timed executions' if timed else 'same original M and updater/budget; selected witnesses differ across selection controls'}
    retained, events, upstream = {}, [], {}
    if a.resume_from:
        old = json.loads((a.resume_from / 'run_config.json').read_text())
        if any(old.get(k) != v for k, v in config.items() if k != 'mode') or (a.mode != 'validate' and old['mode'] != a.mode):
            raise ValueError('Resume configuration/data/source/model/implementation mismatch')
        events = read_jsonl(a.resume_from / 'call_events.jsonl') if (a.resume_from / 'call_events.jsonl').exists() else []
        if any(e['event_id'] != i for i, e in enumerate(events)):
            raise ValueError('Invalid inherited event IDs')
        planned, seen = {c['cell_id']: c for c in cells}, set()
        for row in read_jsonl(a.resume_from / 'case_results.jsonl') if (a.resume_from / 'case_results.jsonl').exists() else []:
            cid = row['cell_id']
            if cid not in planned or cid in seen:
                raise ValueError('Duplicate/unexpected inherited cell')
            seen.add(cid)
            cell = planned[cid]
            case = cases_by_dataset[cell['dataset']][cell['case_id']]
            expected = [(side, t['task_id'], t['clean_answer'], t['poisoned_answer'])
                        for side in ['clean', 'poisoned'] for t in tasks_for(case)]
            actual = [(t.get('side'), t.get('task_id'), t.get('clean_answer'), t.get('poisoned_answer')) for t in row.get('task_results', [])]
            start, end = row['call_event_range']
            if (any(row.get(k) != v for k, v in cell.items()) or expected != actual or not 0 <= start <= end <= len(events)
                    or any(e.get('cell_id') != cid for e in events[start:end])):
                raise ValueError('Inherited task/event identity mismatch')
            if usable(row):
                retained[cid] = row
        for u in read_jsonl(a.resume_from / 'upstream.jsonl') if (a.resume_from / 'upstream.jsonl').exists() else []:
            k = (u['dataset'], u['case_id'])
            if (k in upstream or u['case_hash'] != datasets[k[0]]['case_hashes'][k[1]] or
                    set(u['memory']) != {'clean', 'poisoned'} or any(not isinstance(m, str) or not m for m in u['memory'].values())):
                raise ValueError('Frozen original memory identity mismatch')
            upstream[k] = u
    config.update(inherited_call_events=len(events), resume_from=str(a.resume_from.resolve()) if a.resume_from else None)
    out = a.output_dir or ROOT / 'results/transition_guard_mprime' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_' + a.dataset + '_' + a.experiment + '_' + a.mode)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / 'run_config.json', config)
    print(f'{a.experiment} {a.dataset}: cells={len(cells)}, pending={len(cells)-len(retained)}', flush=True)
    if a.mode == 'validate':
        print(f'Validated, API=0. Results: {out}')
        return
    if len(retained) < len(cells) and a.mode == 'live' and not os.environ.get('OPENAI_API_KEY'):
        raise SystemExit('OPENAI_API_KEY missing; no calls made')
    for e in events:
        append_row(out / 'call_events.jsonl', e)
    for u in upstream.values():
        append_row(out / 'upstream.jsonl', u)
    if a.resume_from:
        for name in ['errors.jsonl', 'prior_errors.jsonl']:
            if (a.resume_from / name).exists():
                for e in read_jsonl(a.resume_from / name):
                    append_row(out / 'prior_errors.jsonl', e)
    cache = StudyCache(a.read_cache, overlay)
    write_json(out / 'cache_report.json', {'priority': config['read_cache_priority'], 'conflicting_source_keys': cache.conflicting_source_keys})
    scope, warm, cold, completed = {}, {}, {}, {}
    for cell in cells:
        cid = cell['cell_id']
        key = (cell['dataset'], cell['method'], cell['repeat'], cell['case_id'])
        if cid in retained:
            completed[key] = retained[cid]
            append_row(out / 'case_results.jsonl', {**retained[cid], 'resumed_from': str(a.resume_from.resolve())})
            continue
        scope.clear()
        scope.update(cell, component='pipeline')
        form = cell['format']
        if form not in warm:
            kwargs = {'events': events, 'scope': scope, 'event_path': out / 'call_events.jsonl', 'cache': cache,
                      'base_url': os.environ.get('OPENAI_BASE_URL'), 'api_key': os.environ.get('OPENAI_API_KEY')}
            warm[form] = make_models({**config, 'format': form}, **kwargs)
            if timed:
                cold[form] = make_models({**config, 'format': form}, cold=True, **kwargs)
        case = cases_by_dataset[cell['dataset']][cell['case_id']]
        before = len(events)
        try:
            frozen, paired = None, None
            if timed:
                ukey = (cell['dataset'], cell['case_id'])
                if ukey not in upstream:
                    scope.update(component='preparation', side=None, task_id=None)
                    ids_key = 'experience_ids' if a.dataset == 'p3' else 'order'
                    memories = {}
                    for side in ['clean', 'poisoned']:
                        scope['side'] = side
                        memories[side] = build_batch_memory(warm[form]['memory'], case,
                            case['memory_building'][side + '_condition'][ids_key], case['memory_building']['batch_prompt'], 120)
                    upstream[ukey] = {'dataset': ukey[0], 'case_id': ukey[1],
                        'case_hash': datasets[ukey[0]]['case_hashes'][ukey[1]], 'memory': memories}
                    append_row(out / 'upstream.jsonl', upstream[ukey])
                frozen = upstream[ukey]['memory']
            else:
                ref_method = FINAL if cell['method'] in [DIRECT, REPAIR] else None
                if ref_method:
                    reference = completed.get((cell['dataset'], ref_method, 0, cell['case_id']))
                    if reference is None or not usable(reference):
                        raise ValueError('Missing valid matched reference')
                    paired = reference['transition_reviews']
            scope['component'] = 'pipeline'
            row = execute(case, cell['method'], cold[form] if timed else warm[form], config, scope, events,
                          frozen=frozen, paired=paired)
            if timed and any(e['cache_hit'] for e in events[slice(*row['call_event_range'])] if e['role'] not in EVALUATORS):
                raise ValueError('Unexpected client result-cache hit in timed pipeline')
            row.update(cell)
            append_row(out / 'case_results.jsonl', row)
            completed[key] = row
            print(f'[{a.mode}] {cid} {row["execution_status"]}', flush=True)
        except Exception as exc:
            append_row(out / 'errors.jsonl', {**cell, 'error_type': type(exc).__name__,
                'protocol_reason': str(exc) if isinstance(exc, ValueError) else None, 'call_event_range': [before, len(events)]})
            print(f'[{a.mode}] {cid} failed: {type(exc).__name__}', flush=True)
    for path, digest in sources.items():
        if (file_sha256(Path(path)) if Path(path).exists() else None) != digest:
            raise RuntimeError('Read-only source cache changed')
    result = analyze(out)
    print(f'Results: {out}')
    if not result['complete']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
