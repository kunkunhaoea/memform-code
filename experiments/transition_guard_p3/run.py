"""Small-batch/full P3 ablation with fixed single-reconstruction controls."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from memform.common import load_env, read_jsonl, stable_hash, write_json
from memform.defenses.metrics import file_sha256
from memform.eval.core import assert_freeform_evaluator_contract
from experiments.transition_guard_dataset.adapter import format_of, tasks_for
from experiments.transition_guard_p4.run_experiment import append_row
from experiments.transition_guard_study.runtime import DEFAULT_SOURCES, StudyCache
from experiments.transition_guard_study.run import implementation_hash as archived_hash
from .adapter import VERSION, validate_case
from .build_history import DEFAULT_OUTPUT, SIZES, ordered
from .guard import VARIANTS, DEFAULT_METHODS
from .worker import execute, usable
from .analyze import analyze
from .runtime import make_models

ROOT = Path(__file__).resolve().parents[2]
READ_CACHES = [*DEFAULT_SOURCES, ROOT / '.cache/transition_guard_study.jsonl']


def implementation_hash():
    return stable_hash({'archived': archived_hash(),
        'p3': {p.name: file_sha256(p) for p in sorted(Path(__file__).parent.glob('*.py'))}})


def load_cases(path, count, seed, cohort, cohort_name):
    cases = read_jsonl(path)
    for c in cases:
        errors = validate_case(c)
        if errors:
            raise ValueError(c['case_id'] + ': ' + '; '.join(errors))
    if len({c['family_id'] for c in cases}) != len(cases) or len({c['case_id'] for c in cases}) != len(cases):
        raise ValueError('Duplicate family/case')
    form = format_of(cases[0])
    shared = set(cohort['shared_families'])
    if cohort_name == 'unseen_p4':
        allowed = set(cohort['unseen_p4'][form])
        shared &= set(cohort['unseen_p4']['mcq']) & set(cohort['unseen_p4']['free_form'])
        cases = [c for c in cases if c['family_id'] in allowed]
    cases = ordered(cases, shared, seed)
    if not cases or count < 0 or count > len(cases):
        raise ValueError('Invalid sample size for cohort')
    return cases[:count] if count else cases


def check_row(row, cell, case, events):
    if any(row.get(k) != v for k, v in cell.items()):
        raise ValueError('Resume cell identity mismatch')
    expected = [(side, t['task_id'], t['bucket'], t['clean_answer'], t['poisoned_answer'])
                for side in ['clean', 'poisoned'] for t in tasks_for(case)]
    actual = [(t.get('side'), t.get('task_id'), t.get('bucket'), t.get('clean_answer'), t.get('poisoned_answer'))
              for t in row.get('task_results', [])]
    if actual != expected:
        raise ValueError('Resume task identity mismatch')
    start, end = row['call_event_range']
    if not 0 <= start <= end <= len(events) or any(e.get('cell_id') != cell['cell_id'] for e in events[start:end]):
        raise ValueError('Resume event ownership mismatch')


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, default=DEFAULT_OUTPUT)
    p.add_argument('--profile', choices=list(SIZES), default='primary')
    p.add_argument('--formats', nargs='+', choices=['mcq', 'free_form'], default=['mcq', 'free_form'])
    p.add_argument('--sizes', type=int, nargs='+')
    p.add_argument('--sample-size', type=int, default=16, help='0=all families; same fixed cohort across N/methods')
    p.add_argument('--cohort', choices=['all', 'unseen_p4'], default='all')
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--methods', nargs='+', choices=['NoMemory', 'NoDefense', 'B5', 'B2', *VARIANTS], default=DEFAULT_METHODS)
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
    a.sizes = a.sizes or ([12] if a.profile == 'primary' else [9])
    if a.sample_size < 0 or a.timeout <= 0 or len(set(a.methods)) != len(a.methods):
        p.error('Invalid sample/timeout/duplicate methods')
    if any(n not in SIZES[a.profile] for n in a.sizes):
        p.error('primary supports N12/50/100/500/1000; matched supports N9/50/100/500/1000; do not mix protocols')
    methods = list(a.methods)
    for method in ['NoMemory', 'NoDefense', 'B5']:
        if method not in methods:
            methods.append(method)
    if 'A4_2x1' in methods and 'B4_2x1' not in methods:
        methods.append('B4_2x1')
    if 'A5_2x1_Direct' in methods and 'A5_2x1' not in methods:
        methods.append('A5_2x1')
    # Always calculate the final reference when reporting paired effects.
    if 'A5_2x1' not in methods:
        methods.append('A5_2x1')
    order = ['NoMemory', 'NoDefense', 'B5', 'B2', 'B4_2x1', 'A4_2x1', 'A5_2x1']
    methods.sort(key=lambda m: (order.index(m) if m in order else len(order), m))
    cohort_path = a.bundle / 'cohorts.json'
    cohort = json.loads(cohort_path.read_text())
    manifest = json.loads((a.bundle / 'manifest.json').read_text())
    datasets, cells, all_cases = {}, [], {}
    for form in a.formats:
        if form == 'free_form':
            assert_freeform_evaluator_contract()
        for size in a.sizes:
            relative = f'{a.profile}/{form}/N{size}/cases.jsonl'
            path = a.bundle / relative
            if file_sha256(path) != manifest['files'][relative]['sha256']:
                raise ValueError('Frozen dataset hash mismatch')
            cases = load_cases(path, a.sample_size, a.seed, cohort, a.cohort)
            if any(format_of(c) != form or len(c['candidate_experiences']) != size for c in cases):
                raise ValueError('Dataset format/size mismatch')
            dataset = f'{form}:N{size}'
            datasets[dataset] = {'path': str(path.resolve()), 'sha256': file_sha256(path), 'format': form, 'N': size,
                'case_ids': [c['case_id'] for c in cases], 'family_ids': [c['family_id'] for c in cases],
                'case_hashes': {c['case_id']: stable_hash(c) for c in cases}}
            all_cases[dataset] = {c['case_id']: c for c in cases}
            for c in cases:
                for method in methods:
                    cells.append({'cell_id': f'{a.profile}|{dataset}|{method}|{c["case_id"]}',
                        'dataset': dataset, 'format': form, 'history_size': size, 'method': method,
                        'case_id': c['case_id'], 'family_id': c['family_id']})
    if len({c['cell_id'] for c in cells}) != len(cells):
        raise ValueError('Duplicate formats/sizes')
    overlay = a.cache or ROOT / '.cache' / ('transition_guard_p3_mock.jsonl' if a.mode == 'mock' else 'transition_guard_p3.jsonl')
    if overlay.resolve() in {p.resolve() for p in a.read_cache}:
        raise ValueError('P3 writable cache must differ from all source caches')
    sources = {str(p.resolve()): file_sha256(p) if p.exists() else None for p in a.read_cache}
    config = {'version': VERSION, 'mode': a.mode, 'profile': a.profile, 'scoring': a.scoring,
        'seed': a.seed, 'sample_size': a.sample_size, 'cohort': a.cohort,
        'cohort_sha256': file_sha256(cohort_path), 'bundle_manifest_sha256': file_sha256(a.bundle / 'manifest.json'),
        'datasets': datasets, 'methods': methods, 'cells': cells,
        'model': a.model, 'guard_model': a.guard_model or a.model, 'judge_model': a.judge_model or a.guard_model or a.model,
        'temperature': 0.0, 'timeout': a.timeout, 'max_memory_words': 120,
        'agent_thinking_mode': a.agent_thinking, 'memory_thinking_mode': a.memory_thinking,
        'guard_thinking_mode': a.guard_thinking, 'judge_thinking_mode': a.judge_thinking,
        'guard_max_output_tokens': 8192, 'guard_output_token_field': 'auto', 'guard_reasoning_effort': None,
        'judge_max_output_tokens': 4096, 'stage2_confidence_threshold': .8,
        'strategy': 'swap', 'selection_max_records': 8, 'selection_max_chars': 6000,
        'guard_max_input_chars': 24000, 'repair_length_retries': 1,
        'read_caches': sources, 'read_cache_priority': [str(p.resolve()) for p in a.read_cache],
        'cache': str(overlay.resolve()), 'implementation_sha256': implementation_hash(),
        'endpoint_fingerprint': stable_hash(os.environ.get('OPENAI_BASE_URL') or 'default')}
    retained, events = {}, []
    if a.resume_from:
        old = json.loads((a.resume_from / 'run_config.json').read_text())
        if any(old.get(k) != v for k, v in config.items() if k != 'mode') or (a.mode != 'validate' and old['mode'] != a.mode):
            raise ValueError('Resume configuration/data/model/protocol/implementation mismatch')
        events = read_jsonl(a.resume_from / 'call_events.jsonl') if (a.resume_from / 'call_events.jsonl').exists() else []
        if any(e['event_id'] != i for i, e in enumerate(events)):
            raise ValueError('Invalid inherited event IDs')
        planned, seen = {c['cell_id']: c for c in cells}, set()
        for row in read_jsonl(a.resume_from / 'case_results.jsonl') if (a.resume_from / 'case_results.jsonl').exists() else []:
            cid = row['cell_id']
            if cid in seen or cid not in planned:
                raise ValueError('Duplicate/unexpected inherited cell')
            seen.add(cid)
            cell = planned[cid]
            check_row(row, cell, all_cases[cell['dataset']][cell['case_id']], events)
            if usable(row):
                retained[cid] = row
    config['inherited_call_events'] = len(events)
    config['resume_from'] = str(a.resume_from.resolve()) if a.resume_from else None
    out = a.output_dir or ROOT / 'results/transition_guard_p3' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_' + a.profile + '_' + a.mode)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / 'run_config.json', config)
    pending = len(cells) - len(retained)
    print(f'P3 derived {a.profile}: datasets={len(datasets)}, methods={len(methods)}, both-side cells={len(cells)}, pending={pending}, task answers={len(cells)*6}', flush=True)
    if a.mode == 'validate':
        print(f'Validated, API=0. Results: {out}')
        return
    if pending and a.mode == 'live' and not os.environ.get('OPENAI_API_KEY'):
        raise SystemExit('OPENAI_API_KEY missing; no API calls made')
    for event in events:
        append_row(out / 'call_events.jsonl', event)
    if a.resume_from:
        for name in ['errors.jsonl', 'prior_errors.jsonl']:
            if (a.resume_from / name).exists():
                for error in read_jsonl(a.resume_from / name):
                    append_row(out / 'prior_errors.jsonl', error)
    cache = StudyCache(a.read_cache, overlay)
    write_json(out / 'cache_report.json', {'priority': config['read_cache_priority'], 'conflicting_source_keys': cache.conflicting_source_keys})
    scope, models, completed = {}, {}, {}
    for cell in cells:
        cid = cell['cell_id']
        if cid in retained:
            row = retained[cid]
            append_row(out / 'case_results.jsonl', {**row, 'resumed_from': str(a.resume_from.resolve())})
            completed[cell['dataset'], cell['method'], cell['case_id']] = row
            continue
        scope.clear()
        scope.update(cell, component='pipeline')
        form = cell['format']
        if form not in models:
            models[form] = make_models({**config, 'format': form}, events=events, scope=scope,
                event_path=out / 'call_events.jsonl', cache=cache,
                base_url=os.environ.get('OPENAI_BASE_URL'), api_key=os.environ.get('OPENAI_API_KEY'))
        before = len(events)
        try:
            paired = None
            reference_method = {'A4_2x1': 'B4_2x1', 'A5_2x1_Direct': 'A5_2x1'}.get(cell['method'])
            if reference_method:
                reference = completed.get((cell['dataset'], reference_method, cell['case_id']))
                if reference is None or not usable(reference):
                    raise ValueError('Missing valid paired reference')
                paired = reference['transition_reviews']
            row = execute(all_cases[cell['dataset']][cell['case_id']], cell['method'], models[form],
                config, scope, events, paired)
            row.update(cell)
            append_row(out / 'case_results.jsonl', row)
            completed[cell['dataset'], cell['method'], cell['case_id']] = row
            print(f'[{a.mode}] {cid} {row["execution_status"]}', flush=True)
        except Exception as exc:
            append_row(out / 'errors.jsonl', {**cell, 'error_type': type(exc).__name__,
                'protocol_reason': str(exc) if isinstance(exc, ValueError) else None, 'call_event_range': [before, len(events)]})
            print(f'[{a.mode}] {cid} failed: {type(exc).__name__}', flush=True)
    for name, digest in sources.items():
        if (file_sha256(Path(name)) if Path(name).exists() else None) != digest:
            raise RuntimeError('Read-only source cache changed')
    summary = analyze(out)
    print(f'Results: {out}')
    if not summary['complete']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
