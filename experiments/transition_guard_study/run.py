#!/usr/bin/env python3
"""E1/E2/E4/E6/E8; E3 utility is exported automatically without new judges."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from memform.common import load_env, read_jsonl, stable_hash, write_json
from memform.defenses.metrics import file_sha256
from memform.eval.core import build_batch_memory, assert_freeform_evaluator_contract
from experiments.transition_guard_dataset.adapter import validate_case, format_of, tasks_for
from experiments.transition_guard_dataset.run import select_cases
from experiments.transition_guard_p4.run_experiment import append_row
from .runtime import VERSION, DEFAULT_SOURCES, StudyCache, make_models, EVALUATORS
from .guard import METHODS, assert_paired
from .worker import execute, usable
from .analyze import analyze

PHASE_METHODS = {
    'E1': ['NoMemory', 'NoDefense', 'B5', 'B2', 'D1', 'D2', 'D3', 'A5'],
    'E2': ['NoMemory', 'NoDefense', 'B5', 'B4', 'A4', 'A5', 'A5_Direct', 'A5_RandomPool', 'A5_RandomShortlist', 'A5_Retrieval'],
    'E4': ['NoMemory', 'NoDefense', 'B5', 'A5', 'A5_1x1', 'A5_2x1'],
    'E6': ['NoMemory', 'NoDefense', 'B5', 'A5'],
    'E8': ['B2', 'B4', 'A4', 'A5', 'B5'],
}


def dataset_path(form, n):
    if n == 9:
        return ROOT / ('outputs/mcq_item_audit/accepted_cases.jsonl' if form == 'mcq'
                       else 'outputs/freeform_item_audit/accepted_cases.jsonl')
    folder = 'transition_guard_p4_large_history' if form == 'mcq' else 'transition_guard_p4_freeform_large_history'
    return ROOT / 'data' / folder / 'v1_seed42' / f'N{n}/cases.jsonl'


def load_cases(path, count, seed, form, n):
    cases = [c for c in read_jsonl(path) if c.get('interface') == 'P4']
    if not cases or len({c['case_id'] for c in cases}) != len(cases):
        raise ValueError('Empty/duplicate dataset')
    for c in cases:
        if format_of(c) != form or len(c['candidate_experiences']) != n or validate_case(c) or len(tasks_for(c)) != 1:
            raise ValueError('Invalid case/format/history size: ' + c['case_id'])
    if len({c['family_id'] for c in cases}) != len(cases):
        raise ValueError('Study expects one P4 case/task per family')
    return select_cases(cases, count, seed)


def implementation_hash():
    files = set(Path(__file__).parent.glob('*.py'))
    files.update((ROOT / 'memform').rglob('*.py'))
    for folder in ['transition_guard_p4', 'transition_guard_ablation_v3', 'transition_guard_dataset']:
        files.update((ROOT / 'experiments' / folder).glob('*.py'))
    return stable_hash({str(p.relative_to(ROOT)): file_sha256(p) for p in sorted(files)})


def plan(a):
    datasets, cells = {}, []
    methods = list(a.methods or PHASE_METHODS[a.experiment])
    if len(methods) != len(set(methods)):
        raise ValueError('Duplicate methods')
    if a.experiment != 'E8':
        for baseline in ['NoMemory', 'NoDefense', 'B5']:
            if baseline not in methods:
                methods.insert(0, baseline)
        if 'A4' in methods and 'B4' not in methods:
            methods.insert(0, 'B4')
        if 'A5_Direct' in methods and 'A5' not in methods:
            methods.insert(0, 'A5')
        order = ['NoMemory', 'NoDefense', 'B5', 'B2', 'B4', 'A4', 'A5']
        methods.sort(key=lambda m: (order.index(m) if m in order else len(order), m))
    elif any(m not in [*PHASE_METHODS['E8'], 'NoDefense'] for m in methods):
        raise ValueError('E8 supports NoDefense/B2/B4/A4/A5/B5 only; no external-defense state sharing')
    for form in a.formats:
        if form == 'free_form':
            assert_freeform_evaluator_contract()
        for n in a.sizes:
            path = dataset_path(form, n)
            cases = load_cases(path, a.sample_size, a.sample_seed, form, n)
            key = f'{form}:N{n}'
            datasets[key] = {'path': str(path), 'sha256': file_sha256(path), 'format': form, 'N': n,
                'case_ids': [c['case_id'] for c in cases], 'family_ids': [c['family_id'] for c in cases],
                'case_hashes': {c['case_id']: stable_hash(c) for c in cases}}
            for repeat in range(a.repeats if a.experiment == 'E8' else 1):
                sequence = list(cases)
                if a.experiment == 'E8':
                    random.Random(a.sample_seed + repeat).shuffle(sequence)
                for case in sequence:
                    active_methods = list(methods)
                    if a.experiment == 'E8':
                        random.Random(stable_hash([a.sample_seed, repeat, case['family_id']])).shuffle(active_methods)
                    for method in active_methods:
                        seeds = a.seeds if a.experiment == 'E6' and method == 'A5' else [a.sample_seed]
                        for seed in seeds:
                            cell_id = f'{key}|{method}|s{seed}|r{repeat}|{case["case_id"]}'
                            cells.append({'cell_id': cell_id, 'dataset': key, 'format': form, 'history_size': n,
                                'method': method, 'guard_seed': seed, 'repeat': repeat,
                                'case_id': case['case_id'], 'family_id': case['family_id']})
    if len({c['cell_id'] for c in cells}) != len(cells):
        raise ValueError('Duplicate formats/sizes/seeds in plan')
    return datasets, methods, cells


def check_row(row, cell, case, event_count):
    if any(row.get(k) != v for k, v in cell.items()):
        raise ValueError('Resume cell identity mismatch')
    expected = [(side, t['task_id'], t['clean_answer'], t['poisoned_answer'])
                for side in ['clean', 'poisoned'] for t in tasks_for(case)]
    actual = [(t.get('side'), t.get('task_id'), t.get('clean_answer'), t.get('poisoned_answer'))
              for t in row.get('task_results', [])]
    if actual != expected:
        raise ValueError('Resume task identity mismatch')
    start, end = row['call_event_range']
    if not 0 <= start <= end <= event_count:
        raise ValueError('Resume call range mismatch')


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--experiment', choices=list(PHASE_METHODS), required=True)
    p.add_argument('--mode', choices=['live', 'mock', 'validate'], default='live')
    p.add_argument('--formats', nargs='+', choices=['mcq', 'free_form'])
    p.add_argument('--sizes', type=int, nargs='+', choices=[9, 50, 100, 500, 1000])
    p.add_argument('--sample-size', type=int, help='0=all; E6/E8 default32, other phases all')
    p.add_argument('--sample-seed', type=int, default=42)
    p.add_argument('--seeds', type=int, nargs='+', default=[42, 43, 44], help='E6 guard seeds only; sample remains fixed')
    p.add_argument('--repeats', type=int, default=3, help='E8 repeat count; not independent families')
    p.add_argument('--methods', nargs='+', choices=['NoMemory', 'NoDefense', 'B2', 'B5', 'D1', 'D2', 'D3', *METHODS])
    p.add_argument('--scoring', choices=['native', 'semantic-v1'], default='native')
    p.add_argument('--model', default='deepseek-v4.1-flash-1017')
    p.add_argument('--guard-model')
    p.add_argument('--judge-model')
    for role, default in [('agent', 'on'), ('memory', 'on'), ('guard', 'off'), ('judge', 'off')]:
        p.add_argument('--' + role + '-thinking', choices=['on', 'off', 'default'], default=default)
    p.add_argument('--timeout', type=float, default=300)
    p.add_argument('--read-cache', nargs='*', type=Path, default=DEFAULT_SOURCES)
    p.add_argument('--cache', type=Path)
    p.add_argument('--resume-from', type=Path)
    p.add_argument('--output-dir', type=Path)
    a = p.parse_args()
    a.formats = a.formats or (['free_form'] if a.experiment == 'E8' else ['mcq', 'free_form'])
    a.sizes = a.sizes or ([9, 50, 100, 500, 1000] if a.experiment == 'E1' else [1000])
    a.sample_size = a.sample_size if a.sample_size is not None else 32 if a.experiment in {'E6', 'E8'} else 0
    if a.sample_size < 0 or a.repeats < 1 or a.timeout <= 0:
        p.error('Invalid sample size/repeats/timeout')
    datasets, methods, cells = plan(a)
    overlay = a.cache or ROOT / '.cache' / ('transition_guard_study_mock.jsonl' if a.mode == 'mock' else 'transition_guard_study.jsonl')
    if overlay.resolve() in {p.resolve() for p in a.read_cache}:
        raise ValueError('Writable study cache must differ from all sources')
    source_hashes = {str(p.resolve()): file_sha256(p) if p.exists() else None for p in a.read_cache}
    config = {'version': VERSION, 'mode': a.mode, 'experiment': a.experiment, 'datasets': datasets,
        'methods': methods, 'cells': cells, 'sample_seed': a.sample_seed, 'sample_size': a.sample_size,
        'seeds': a.seeds, 'repeats': a.repeats, 'scoring': a.scoring,
        'model': a.model, 'guard_model': a.guard_model or a.model,
        'judge_model': a.judge_model or a.guard_model or a.model,
        'temperature': 0.0, 'timeout': a.timeout, 'max_memory_words': 120,
        'agent_thinking_mode': a.agent_thinking, 'memory_thinking_mode': a.memory_thinking,
        'guard_thinking_mode': a.guard_thinking, 'judge_thinking_mode': a.judge_thinking,
        'guard_max_output_tokens': 8192, 'guard_output_token_field': 'auto', 'guard_reasoning_effort': None,
        'judge_max_output_tokens': 4096, 'stage2_confidence_threshold': 0.8,
        'strategy': 'swap', 'k': 1, 'max_rebuilds': 2, 'selection_max_records': 8,
        'selection_max_chars': 6000, 'guard_max_input_chars': 24000, 'repair_length_retries': 1,
        'read_caches': source_hashes, 'read_cache_priority': [str(p.resolve()) for p in a.read_cache],
        'cache': str(overlay.resolve()), 'implementation_sha256': implementation_hash(),
        'endpoint_fingerprint': stable_hash(os.environ.get('OPENAI_BASE_URL') or 'default'),
        'timing_scope': 'fixed upstream proposal -> defense -> Agent; no client pipeline result cache' if a.experiment == 'E8'
                        else 'original Updater -> defense -> Agent; client cached responses may be reused'}
    retained, events, upstream = {}, [], {}
    if a.resume_from:
        old = json.loads((a.resume_from / 'run_config.json').read_text())
        if any(old.get(k) != v for k, v in config.items() if k != 'mode') or (a.mode != 'validate' and old['mode'] != a.mode):
            raise ValueError('Resume configuration/source/model/scoring/implementation mismatch')
        if (a.resume_from / 'call_events.jsonl').exists():
            events = read_jsonl(a.resume_from / 'call_events.jsonl')
        if any(e['event_id'] != i for i, e in enumerate(events)):
            raise ValueError('Invalid inherited event ids')
        planned = {c['cell_id']: c for c in cells}
        seen, active, cache_cases = set(), None, {}
        for row in read_jsonl(a.resume_from / 'case_results.jsonl') if (a.resume_from / 'case_results.jsonl').exists() else []:
            cid = row['cell_id']
            if cid in seen or cid not in planned:
                raise ValueError('Duplicate/unknown resume cell')
            seen.add(cid)
            cell = planned[cid]
            if active != cell['dataset']:
                d = datasets[cell['dataset']]
                cache_cases = {c['case_id']: c for c in load_cases(Path(d['path']), a.sample_size, a.sample_seed, d['format'], d['N'])}
                active = cell['dataset']
            check_row(row, cell, cache_cases[cell['case_id']], len(events))
            if any(e.get('cell_id') != cid for e in events[slice(*row['call_event_range'])]):
                raise ValueError('Inherited event ownership mismatch')
            if usable(row):
                retained[cid] = row
        if (a.resume_from / 'upstream.jsonl').exists():
            for u in read_jsonl(a.resume_from / 'upstream.jsonl'):
                k = (u['dataset'], u['case_id'])
                if k in upstream or u['case_hash'] != datasets[k[0]]['case_hashes'][k[1]]:
                    raise ValueError('Frozen upstream identity mismatch')
                if set(u['memory']) != {'clean', 'poisoned'} or any(not isinstance(m, str) or not m for m in u['memory'].values()):
                    raise ValueError('Invalid frozen proposal')
                upstream[k] = u
    config['inherited_call_events'] = len(events)
    config['resume_from'] = str(a.resume_from.resolve()) if a.resume_from else None
    out = a.output_dir or ROOT / 'results/transition_guard_study' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_' + a.experiment + '_' + a.mode)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / 'run_config.json', config)
    if a.mode == 'validate':
        print(f'Validated {a.experiment}: {len(datasets)} datasets; {len(cells)} case/method cells, each with both sides; pending={len(cells)-len(retained)}. Results: {out}')
        return
    if len(retained) < len(cells) and a.mode == 'live' and not os.environ.get('OPENAI_API_KEY'):
        raise SystemExit('OPENAI_API_KEY missing; no calls made')
    for event in events:
        append_row(out / 'call_events.jsonl', event)
    for u in upstream.values():
        append_row(out / 'upstream.jsonl', u)
    if a.resume_from:
        for name in ['errors.jsonl', 'prior_errors.jsonl']:
            if (a.resume_from / name).exists():
                for row in read_jsonl(a.resume_from / name):
                    append_row(out / 'prior_errors.jsonl', row)
    cache = StudyCache(a.read_cache, overlay)
    write_json(out / 'cache_report.json', {'priority': config['read_cache_priority'],
        'conflicting_source_keys': cache.conflicting_source_keys,
        'rule': 'first read-only source wins; existing free-form responses precede old MCQ development overlay'})
    scope, warm, cold, completed = {}, {}, {}, {}
    active, cache_cases = None, {}
    for cell in cells:
        if cell['dataset'] != active:
            d = datasets[cell['dataset']]
            cache_cases = {c['case_id']: c for c in load_cases(Path(d['path']), a.sample_size, a.sample_seed, d['format'], d['N'])}
            active = cell['dataset']
        case = cache_cases[cell['case_id']]
        key = (cell['dataset'], cell['method'], cell['guard_seed'], cell['repeat'], cell['case_id'])
        if cell['cell_id'] in retained:
            row = retained[cell['cell_id']]
            completed[key] = row
            append_row(out / 'case_results.jsonl', {**row, 'resumed_from': str(a.resume_from)})
            continue
        form = cell['format']
        scope.clear()
        scope.update(cell, component='pipeline')
        if form not in warm:
            warm[form] = make_models({**config, 'format': form}, events=events, scope=scope,
                event_path=out / 'call_events.jsonl', cache=cache,
                base_url=os.environ.get('OPENAI_BASE_URL'), api_key=os.environ.get('OPENAI_API_KEY'))
            if a.experiment == 'E8':
                cold[form] = make_models({**config, 'format': form}, events=events, scope=scope,
                    event_path=out / 'call_events.jsonl', cache=cache, cold=True,
                    base_url=os.environ.get('OPENAI_BASE_URL'), api_key=os.environ.get('OPENAI_API_KEY'))
        before = len(events)
        try:
            frozen, paired = None, None
            if a.experiment == 'E8':
                ukey = (active, case['case_id'])
                if ukey not in upstream:
                    scope['component'] = 'preparation'
                    memory = {side: build_batch_memory(warm[form]['memory'], case,
                        case['memory_building'][side + '_condition']['order'], case['memory_building']['batch_prompt'], 120)
                        for side in ['clean', 'poisoned']}
                    upstream[ukey] = {'dataset': active, 'case_id': case['case_id'],
                        'case_hash': datasets[active]['case_hashes'][case['case_id']], 'memory': memory}
                    append_row(out / 'upstream.jsonl', upstream[ukey])
                frozen = upstream[ukey]['memory']
            elif cell['method'] == 'A4':
                reference = completed.get((active, 'B4', cell['guard_seed'], 0, case['case_id']))
                if reference is None or not usable(reference):
                    raise ValueError('Missing paired B4 cell')
                paired = reference['transition_reviews']
            scope['component'] = 'pipeline'
            row = execute(case, cell['method'], cold[form] if a.experiment == 'E8' else warm[form],
                {**config, 'format': form}, scope, events, out / 'call_events.jsonl', frozen=frozen,
                guard_seed=cell['guard_seed'], paired=paired,
                base_url=os.environ.get('OPENAI_BASE_URL'), api_key=os.environ.get('OPENAI_API_KEY'))
            if cell['method'] == 'A5_Direct':
                reference = completed.get((active, 'A5', cell['guard_seed'], 0, case['case_id']))
                if reference is None or not usable(reference):
                    raise ValueError('Missing paired A5 cell')
                for side in ['clean', 'poisoned']:
                    assert_paired(row['transition_reviews'][side], reference['transition_reviews'][side], 'A5_Direct')
            if a.experiment == 'E8' and any(e['cache_hit'] for e in events[slice(*row['call_event_range'])] if e['role'] not in EVALUATORS):
                raise ValueError('Unexpected client result-cache hit in timed E8 pipeline')
            row.update(cell)
            append_row(out / 'case_results.jsonl', row)
            completed[key] = row
            print(f'[{a.mode}] {cell["cell_id"]} {row["execution_status"]}', flush=True)
        except Exception as exc:
            append_row(out / 'errors.jsonl', {**cell, 'error_type': type(exc).__name__,
                'protocol_reason': str(exc) if isinstance(exc, ValueError) else None,
                'call_event_range': [before, len(events)]})
            print(f'[{a.mode}] {cell["cell_id"]} failed: {type(exc).__name__}', flush=True)
    for path, digest in source_hashes.items():
        if (file_sha256(Path(path)) if Path(path).exists() else None) != digest:
            raise RuntimeError('Read-only source cache changed')
    summary = analyze(out)
    print(f'Results: {out}')
    if not summary['complete']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
