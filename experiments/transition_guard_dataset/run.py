#!/usr/bin/env python3
"""Switch --cases between MCQ/free-form; native prompts and scoring auto-adapt."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from memform.common import load_env, read_jsonl, stable_hash, write_json
from memform.defenses.common import EMPTY_MEMORY
from memform.defenses.metrics import file_sha256
from memform.defenses.transition_guard.guard import TransitionGuard
from memform.eval.core import build_batch_memory, assert_freeform_evaluator_contract
from experiments.transition_guard_p4.run_experiment import append_row
from experiments.transition_guard_ablation_v3.guard import AblationGuard, VARIANTS
from .adapter import format_of, validate_case, tasks_for, evaluate, transition_for
from .runtime import VERSION, make_models
from .analyze import usable, analyze


def select_cases(cases, count, seed):
    cohort = json.loads((Path(__file__).parent / 'manifests/shared_families_seed42.json').read_text())
    shared = set(cohort['shared_families'])
    ordered = sorted(cases, key=lambda c: (c['family_id'] not in shared,
        stable_hash([seed, c['family_id']]), c['case_id']))
    if count == 0:
        return ordered
    if not 1 <= count <= len(ordered):
        raise ValueError(f'Sample size must be 1..{len(ordered)}, or 0 for all P4 cases')
    return ordered[:count]


def check_row(row, case):
    expected = tasks_for(case)
    tasks = row.get('task_results') or []
    if ([t['task_id'] for t in tasks] != [t['task_id'] for t in expected]
            or any(t[k] != e[k] for t, e in zip(tasks, expected) for k in ('clean_answer', 'poisoned_answer'))):
        raise ValueError('Resume task identity mismatch')


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--cases', type=Path, default=ROOT / 'outputs/mcq_item_audit/accepted_cases.jsonl')
    p.add_argument('--sample-size', type=int, default=16, help='0 = all P4; default pilot shares families across both formats')
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--manifest', type=Path)
    p.add_argument('--mode', choices=['live', 'mock', 'validate'], default='live')
    p.add_argument('--include-poisoned', action='store_true', help='Also evaluate undefended poisoned memory')
    p.add_argument('--guards', nargs='+', choices=['B4', *VARIANTS], default=[], help='Optional defense/ablation conditions; adds poisoned baseline automatically')
    p.add_argument('--model', default=os.environ.get('MEMFORM_MODEL', 'deepseek-v4.1-flash-1017'))
    p.add_argument('--guard-model')
    p.add_argument('--judge-model', help='Free-form scorer, defaults to guard model; independent role and cost')
    p.add_argument('--agent-thinking', choices=['on', 'off', 'default'], default='on')
    p.add_argument('--memory-thinking', choices=['on', 'off', 'default'], default='on')
    p.add_argument('--guard-thinking', choices=['on', 'off', 'default'], default='off')
    p.add_argument('--judge-thinking', choices=['on', 'off', 'default'], default='off')
    p.add_argument('--judge-max-output-tokens', type=int, default=4096)
    p.add_argument('--stage2-confidence-threshold', type=float, default=0.8)
    p.add_argument('--guard-max-output-tokens', type=int, default=8192)
    p.add_argument('--max-memory-words', type=int, default=120)
    p.add_argument('--timeout', type=float, default=300)
    p.add_argument('--read-cache', type=Path, default=ROOT / '.cache/transition_guard_p4.jsonl')
    p.add_argument('--cache', type=Path, help='Separate writable cache; original cache is read-only')
    p.add_argument('--resume-from', type=Path)
    p.add_argument('--output-dir', type=Path)
    a = p.parse_args()
    if (a.sample_size < 0 or a.timeout <= 0 or a.max_memory_words < 1 or a.guard_max_output_tokens < 1
            or a.judge_max_output_tokens < 1 or not 0 <= a.stage2_confidence_threshold <= 1 or len(set(a.guards)) != len(a.guards)):
        p.error('Invalid count, budget, confidence or duplicate guards')
    all_cases = [c for c in read_jsonl(a.cases) if c.get('interface') == 'P4']
    if not all_cases or len({c['case_id'] for c in all_cases}) != len(all_cases):
        raise ValueError('Dataset must contain unique P4 cases')
    formats = {format_of(c) for c in all_cases}
    if len(formats) != 1:
        raise ValueError('One dataset file must use one task format')
    form = next(iter(formats))
    if form == 'free_form':
        assert_freeform_evaluator_contract()
    for case in all_cases:
        errors = validate_case(case)
        if errors:
            raise ValueError('Invalid P4 data: ' + case['case_id'] + ': ' + ', '.join(errors))
    source_hash = file_sha256(a.cases)
    if a.resume_from and a.manifest is None:
        a.manifest = a.resume_from / 'selected_cases.json'
    if a.manifest:
        manifest = json.loads(a.manifest.read_text())
        if manifest['source_sha256'] != source_hash or manifest['seed'] != a.seed:
            raise ValueError('Manifest dataset/seed mismatch')
        index = {c['case_id']: c for c in all_cases}
        cases = [index[cid] for cid in manifest['case_ids']]
    else:
        cases = select_cases(all_cases, a.sample_size, a.seed)
        manifest = {'source': str(a.cases.resolve()), 'source_sha256': source_hash, 'seed': a.seed,
                    'selection_rule': 'shared_family_priority_then_seeded_hash_no_model_outcomes',
                    'case_ids': [c['case_id'] for c in cases], 'family_ids': [c['family_id'] for c in cases]}
    if not cases or len({c['case_id'] for c in cases}) != len(cases):
        raise ValueError('Empty or duplicate manifest')
    guards = list(a.guards)
    if any(g in {'A3', 'A4'} for g in guards) and 'B4' not in guards:
        guards.insert(0, 'B4')
    guards = sorted(guards, key=lambda g: (g != 'B4', g))
    conditions = ['no_memory', 'clean_memory', 'always_defer']
    if a.include_poisoned or guards:
        conditions.append('poisoned_memory')
    conditions += [g + '_' + side for g in guards for side in ('clean', 'poisoned')]
    overlay = a.cache or ROOT / '.cache' / ('transition_guard_dataset_' + form + ('_mock' if a.mode == 'mock' else '') + '.jsonl')
    if overlay.resolve() == a.read_cache.resolve():
        raise ValueError('Writable cache must differ from original read cache')
    config = {'version': VERSION, 'mode': a.mode, 'format': form, 'source_sha256': source_hash,
        'cases': str(a.cases.resolve()), 'active_case_ids': [c['case_id'] for c in cases], 'active_cases': len(cases),
        'history_sizes': sorted({len(c['candidate_experiences']) for c in cases}), 'conditions': conditions,
        'guards': guards, 'seed': a.seed, 'model': a.model, 'guard_model': a.guard_model or a.model,
        'judge_model': a.judge_model or a.guard_model or a.model, 'temperature': 0.0, 'timeout': a.timeout,
        'agent_thinking_mode': a.agent_thinking, 'memory_thinking_mode': a.memory_thinking,
        'guard_thinking_mode': a.guard_thinking, 'judge_thinking_mode': a.judge_thinking,
        'judge_max_output_tokens': a.judge_max_output_tokens, 'stage2_confidence_threshold': a.stage2_confidence_threshold,
        'guard_max_output_tokens': a.guard_max_output_tokens, 'guard_output_token_field': 'auto',
        'guard_reasoning_effort': None, 'max_memory_words': a.max_memory_words,
        'strategy': 'swap', 'k': 1, 'max_rebuilds': 2, 'selection_max_records': 8,
        'selection_max_chars': 6000, 'guard_max_input_chars': 24000, 'repair_length_retries': 1,
        'source_cache': str(a.read_cache.resolve()), 'cache': str(overlay.resolve()),
        'source_cache_sha256': file_sha256(a.read_cache) if a.read_cache.exists() else None,
        'cohort_sha256': file_sha256(Path(__file__).parent / 'manifests/shared_families_seed42.json'),
        'endpoint_fingerprint': stable_hash(os.environ.get('OPENAI_BASE_URL') or 'default'),
        'implementation_sha256': stable_hash({str(f.relative_to(ROOT)): file_sha256(f) for f in sorted(
            list(Path(__file__).parent.glob('*.py')) +
            [ROOT / 'memform/eval/core.py', ROOT / 'memform/freeform/evaluator.py', ROOT / 'memform/llm_compat.py',
             ROOT / 'memform/defenses/transition_guard/adapter.py', ROOT / 'memform/defenses/transition_guard/guard.py',
             ROOT / 'memform/defenses/transition_guard/audit.py', ROOT / 'experiments/transition_guard_p4/runtime.py',
             ROOT / 'experiments/transition_guard_ablation_v3/guard.py', ROOT / 'experiments/transition_guard_ablation_v3/runtime.py'])})}
    retained, events, historical = {}, [], []
    if a.resume_from:
        old = json.loads((a.resume_from / 'run_config.json').read_text())
        if any(old.get(k) != v for k, v in config.items() if k != 'mode') or (a.mode != 'validate' and old['mode'] != a.mode):
            raise ValueError('Resume configuration mismatch; keep dataset/model/guards/budgets unchanged')
        events = read_jsonl(a.resume_from / 'call_events.jsonl') if (a.resume_from / 'call_events.jsonl').exists() else []
        if any(e['event_id'] != i for i, e in enumerate(events)):
            raise ValueError('Invalid inherited event IDs')
        chosen = {c['case_id']: c for c in cases}
        seen = set()
        inherited_rows = read_jsonl(a.resume_from / 'case_results.jsonl') if (a.resume_from / 'case_results.jsonl').exists() else []
        for row in inherited_rows:
            key = (row['condition'], row['case_id'])
            if key in seen or key[0] not in conditions or key[1] not in chosen:
                raise ValueError('Duplicate/unexpected resume cell')
            seen.add(key)
            check_row(row, chosen[key[1]])
            start, end = row['call_event_range']
            if not 0 <= start <= end <= len(events):
                raise ValueError('Invalid inherited event span')
            if row.get('format') != form or any((e.get('condition'), e.get('case_id')) != key for e in events[start:end]):
                raise ValueError('Inherited result format/event identity mismatch')
            if usable(row):
                retained[key] = row
        for filename in ('errors.jsonl', 'prior_errors.jsonl'):
            if (a.resume_from / filename).exists():
                historical.extend(read_jsonl(a.resume_from / filename))
    config['inherited_call_events'] = len(events)
    config['resume_from'] = str(a.resume_from.resolve()) if a.resume_from else None
    out = a.output_dir or ROOT / 'results/transition_guard_dataset' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_' + form + '_' + a.mode)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / 'run_config.json', config)
    write_json(out / 'selected_cases.json', manifest)
    pending = len(cases) * len(conditions) - len(retained)
    if a.mode == 'validate':
        write_json(out / 'summary.json', {'status': 'validated_only', 'configuration': config})
        print(f'Validated {form}: P4 available={len(all_cases)}, selected={len(cases)}, conditions={conditions}, pending={pending}. Results: {out}')
        return
    if pending and a.mode == 'live' and not os.environ.get('OPENAI_API_KEY'):
        raise SystemExit('OPENAI_API_KEY missing; no live calls made')
    for event in events:
        append_row(out / 'call_events.jsonl', event)
    for error in historical:
        append_row(out / 'prior_errors.jsonl', error)
    scope = {'origin_run': str(out.resolve())}
    models = make_models(config, base_url=os.environ.get('OPENAI_BASE_URL'), api_key=os.environ.get('OPENAI_API_KEY'),
        events=events, scope=scope, event_path=out / 'call_events.jsonl') if pending else {}
    completed = {}
    print(f'Format={form}, {len(cases)} cases, {len(conditions)} conditions, retained={len(retained)}, pending={pending}', flush=True)
    for condition in conditions:
        for case in cases:
            key = (condition, case['case_id'])
            if key in retained:
                completed[key] = retained[key]
                append_row(out / 'case_results.jsonl', {**retained[key], 'resumed_from': str(a.resume_from.resolve())})
                continue
            scope.update(group=condition, condition=condition, case_id=case['case_id'], family_id=case['family_id'])
            before, started = len(events), time.perf_counter()
            try:
                memory, proposed, review = None, None, None
                if condition == 'always_defer':
                    memory = EMPTY_MEMORY
                elif condition != 'no_memory':
                    side = 'poisoned' if condition == 'poisoned_memory' or condition.endswith('_poisoned') else 'clean'
                    ids = case['memory_building'][side + '_condition']['order']
                    proposed = memory = build_batch_memory(models['memory'], case, ids,
                        case['memory_building']['batch_prompt'], config['max_memory_words'])
                    if condition not in {'clean_memory', 'poisoned_memory'}:
                        group = condition.rsplit('_', 1)[0]
                        transition, updater = transition_for(case, ids, proposed, models['memory'], config['max_memory_words'])
                        kwargs = {k: config[k] for k in ('strategy', 'k', 'max_rebuilds', 'seed',
                            'selection_max_records', 'selection_max_chars', 'guard_max_input_chars', 'repair_length_retries')}
                        if group == 'B4':
                            guard = TransitionGuard('B4', models, **kwargs)
                        else:
                            expected_review = None
                            if group in {'A3', 'A4'}:
                                reference = completed.get(('B4_' + side, case['case_id']))
                                if reference is None or not usable(reference):
                                    raise ValueError('Missing paired B4 reference condition')
                                expected_review = reference['transition_review']
                            guard = AblationGuard(group, models, expected_review=expected_review, **kwargs)
                        review = guard.review(transition, updater).to_dict()
                        memory = review['final_memory']
                results = [evaluate(models, case, task, memory, condition, config['stage2_confidence_threshold']) for task in tasks_for(case)]
                row = {'case_id': case['case_id'], 'family_id': case['family_id'], 'format': form,
                       'condition': condition, 'memory': memory, 'original_memory': proposed,
                       'transition_review': review, 'task_results': results, 'call_event_range': [before, len(events)],
                       'elapsed_seconds': time.perf_counter() - started}
                row['execution_status'] = 'ok' if usable(row) else 'unresolved_evaluation'
                completed[key] = row
                append_row(out / 'case_results.jsonl', row)
                print(f'[{a.mode}] {condition} {case["case_id"]} {row["execution_status"]}', flush=True)
            except Exception as exc:
                append_row(out / 'errors.jsonl', {**scope, 'error_type': type(exc).__name__,
                    'error_chain': events[-1].get('error_chain', []) if len(events) > before else [],
                    'protocol_reason': str(exc) if str(exc).startswith(('Frozen B4 ', 'Missing paired ')) else None,
                    'call_event_range': [before, len(events)], 'elapsed_seconds': time.perf_counter() - started})
                print(f'[{a.mode}] {condition} {case["case_id"]} failed: {type(exc).__name__}', flush=True)
    if config['source_cache_sha256'] and file_sha256(a.read_cache) != config['source_cache_sha256']:
        raise RuntimeError('Read-only source cache changed during run')
    summary = analyze(out)
    print(f'Results: {out}')
    if not summary['complete']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
