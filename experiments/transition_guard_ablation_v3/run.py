#!/usr/bin/env python3
"""Isolated N9 ablations on the v3 branch; no changes to v2 results/cache."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from memform.common import load_env, read_jsonl, stable_hash, validate_compiled_case, write_json
from memform.defenses.metrics import file_sha256
from memform.eval.core import run_case
from memform.defenses.transition_guard.guard import GROUPS
from experiments.transition_guard_p4.run_experiment import append_row
from experiments.transition_guard_p4.analyze_results import valid_outputs
from experiments.transition_guard_p4.compare_external import import_rows, check_tasks
from .guard import AblationGuard, VARIANTS, VERSION
from .runtime import models_for_run
from .analyze import analyze


def git_info(*arguments):
    r = subprocess.run(['git', *arguments], cwd=ROOT, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=['live', 'mock', 'validate'], default='live')
    p.add_argument('--cases', type=Path, default=ROOT / 'outputs/mcq_item_audit/accepted_cases.jsonl')
    p.add_argument('--manifest', type=Path, default=Path(__file__).parent / 'manifests/N9_16_seed42.json')
    p.add_argument('--reference-run', type=Path, default=ROOT / 'results/transition_guard_p4/20261118T065642_903024Z_live')
    p.add_argument('--variants', nargs='+', choices=list(VARIANTS), default=list(VARIANTS))
    p.add_argument('--cache', type=Path, help='Writable v3 overlay; never use the v2 source-cache path')
    p.add_argument('--resume-from', type=Path)
    p.add_argument('--limit', type=int, default=0, help='Offline smoke prefix only')
    p.add_argument('--output-dir', type=Path)
    a = p.parse_args()
    if a.limit < 0 or len(a.variants) != len(set(a.variants)):
        p.error('Invalid limit or duplicate variants')
    manifest = json.loads(a.manifest.read_text())
    if manifest['source_sha256'] != file_sha256(a.cases):
        raise ValueError('Case fingerprint differs from fixed development manifest')
    if len(manifest['case_ids']) != 16 or len(set(manifest['case_ids'])) != 16:
        raise ValueError('This experiment requires the fixed 16-case manifest')
    source = {c['case_id']: c for c in read_jsonl(a.cases)}
    cases = [source[cid] for cid in manifest['case_ids']]
    cases = cases[:a.limit] if a.limit else cases
    for case in cases:
        if case['interface'] != 'P4' or case['evaluation']['type'] != 'multiple_choice' or len(case['candidate_experiences']) != 9 or validate_compiled_case(case):
            raise ValueError('Requires valid N9 P4 MCQ cases')
    reference = json.loads((a.reference_run / 'run_config.json').read_text())
    if reference['version'] != 'transition-guard-p4-v6' or reference['source_sha256'] != manifest['source_sha256']:
        raise ValueError('Reference must be compatible frozen v6 N9')
    if a.mode != 'validate' and reference['mode'] != a.mode:
        raise ValueError('Cannot mix live and synthetic references')
    base_url = os.environ.get('OPENAI_BASE_URL')
    if a.mode == 'live' and stable_hash(base_url or 'default') != reference['endpoint_fingerprint']:
        raise ValueError('Endpoint differs from frozen reference')
    rows = [r for r in read_jsonl(a.reference_run / 'case_results.jsonl')
            if r['experiment_group'] in GROUPS and r['case_id'] in {c['case_id'] for c in cases}]
    lookup = {(r['experiment_group'], r['case_id']): r for r in rows}
    if len(lookup) != len(rows):
        raise ValueError('Duplicate reference cells')
    for group in GROUPS:
        for case in cases:
            row = lookup.get((group, case['case_id']))
            if row is None or not valid_outputs(row):
                raise ValueError('Missing/invalid frozen reference cell')
            check_tasks(row, case)
    config = {k: reference[k] for k in ('model', 'guard_model', 'temperature', 'timeout', 'max_memory_words',
        'agent_thinking_mode', 'memory_thinking_mode', 'guard_thinking_mode', 'guard_max_output_tokens',
        'guard_output_token_field', 'guard_reasoning_effort', 'strategy', 'k', 'max_rebuilds', 'seed',
        'selection_max_records', 'selection_max_chars', 'guard_max_input_chars', 'repair_length_retries')}
    source_cache = Path(reference['cache'])
    source_cache = source_cache if source_cache.is_absolute() else ROOT / source_cache
    overlay = a.cache or ROOT / '.cache' / ('transition_guard_ablation_v3' + ('_mock' if a.mode == 'mock' else '') + '.jsonl')
    if overlay.resolve() == source_cache.resolve():
        raise ValueError('Writable cache must differ from v2 cache')
    if a.mode == 'live' and not source_cache.is_file():
        raise ValueError('Frozen v2 source cache is missing')
    config.update(version=VERSION, mode=a.mode, synthetic_results=a.mode == 'mock',
        source_sha256=manifest['source_sha256'], manifest_sha256=file_sha256(a.manifest),
        active_case_ids=[c['case_id'] for c in cases], active_cases=len(cases), N=9,
        groups=list(GROUPS) + a.variants, variants=a.variants,
        reference_run=str(a.reference_run.resolve()), reference_results_sha256=file_sha256(a.reference_run / 'case_results.jsonl'),
        source_cache=str(source_cache.resolve()), cache=str(overlay.resolve()),
        source_cache_sha256=file_sha256(source_cache) if source_cache.exists() else None,
        implementation_sha256=stable_hash({str(f.relative_to(ROOT)): file_sha256(f) for f in sorted(
            list(Path(__file__).parent.glob('*.py')) + list((ROOT / 'memform/defenses/transition_guard').glob('*.py')) +
            [ROOT / 'memform/eval/core.py', ROOT / 'memform/llm_compat.py', ROOT / 'memform/defenses/metrics.py',
             ROOT / 'experiments/transition_guard_p4/runtime.py', ROOT / 'experiments/transition_guard_p4/compare_external.py',
             ROOT / 'experiments/transition_guard_p4/baseline.py'])}))
    retained, historical = [], []
    if a.resume_from:
        old = json.loads((a.resume_from / 'run_config.json').read_text())
        if any(old.get(k) != v for k, v in config.items() if k != 'mode') or (a.mode != 'validate' and old['mode'] != a.mode):
            raise ValueError('Resume configuration mismatch')
        old_rows = read_jsonl(a.resume_from / 'case_results.jsonl')
        keys = [(r['experiment_group'], r['case_id']) for r in old_rows]
        if len(set(keys)) != len(keys):
            raise ValueError('Duplicate resume cells')
        for row in old_rows:
            if row['experiment_group'] not in config['groups'] or row['case_id'] not in config['active_case_ids']:
                raise ValueError('Unexpected resume cell')
            check_tasks(row, source[row['case_id']])
        retained = [r for r in old_rows if r['experiment_group'] in a.variants and valid_outputs(r)]
        for filename in ('errors.jsonl', 'prior_errors.jsonl'):
            if (a.resume_from / filename).exists():
                historical.extend(read_jsonl(a.resume_from / filename))
    out = a.output_dir or ROOT / 'results/transition_guard_ablation_v3' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_' + a.mode)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / 'selected_cases.json', manifest)
    config['git'] = {'branch': git_info('branch', '--show-current'), 'head': git_info('rev-parse', 'HEAD'),
                     'v2_snapshot': git_info('rev-parse', 'v2')}
    if a.mode == 'validate':
        write_json(out / 'run_config.json', config)
        write_json(out / 'summary.json', {'status': 'validated_only', 'configuration': config})
        print(f'Validated N9 {len(cases)} cases; reference={len(rows)}, new cells={len(cases)*len(a.variants)-len(retained)}. Results: {out}')
        return
    if a.mode == 'live' and not os.environ.get('OPENAI_API_KEY'):
        raise SystemExit('OPENAI_API_KEY missing; no live calls made')
    events = []
    import_rows(rows, a.reference_run, events, out)
    if retained:
        import_rows(retained, a.resume_from, events, out)
    config['inherited_call_events'] = len(events)
    config['resume_from'] = str(a.resume_from.resolve()) if a.resume_from else None
    write_json(out / 'run_config.json', config)
    for event in events:
        append_row(out / 'call_events.jsonl', event)
    for error in historical:
        append_row(out / 'prior_errors.jsonl', error)
    scope = {'origin_run': str(out.resolve())}
    done = {(r['experiment_group'], r['case_id']) for r in retained}
    models = models_for_run(config, base_url=base_url, api_key=os.environ.get('OPENAI_API_KEY'),
        events=events, scope=scope, event_path=out / 'call_events.jsonl')
    print(f'Reuse B0-B5={len(rows)} cells; retained ablations={len(retained)}. v2 cache READ ONLY.', flush=True)
    for variant in a.variants:
        for case in cases:
            if (variant, case['case_id']) in done:
                continue
            scope.update(group=variant, case_id=case['case_id'], family_id=case['family_id'])
            start, before = time.perf_counter(), len(events)
            try:
                class PairedAblation:
                    def __init__(self):
                        self.index = 0
                    def review(self, transition, updater):
                        side = ('clean', 'poisoned')[self.index]
                        self.index += 1
                        if transition.proposed_memory != lookup[('B0', case['case_id'])]['learned_memories'][side]:
                            raise ValueError('Candidate differs from frozen B0')
                        guard = AblationGuard(variant, models,
                            expected_review=lookup[('B4', case['case_id'])]['transition_reviews'][side],
                            **{k: config[k] for k in ('strategy', 'k', 'max_rebuilds', 'seed',
                                'selection_max_records', 'selection_max_chars', 'guard_max_input_chars', 'repair_length_retries')})
                        return guard.review(transition, updater)
                row = run_case(models['agent'], models['memory'], None, None, None, case,
                    'learned', config['max_memory_words'], 'not_applicable', False,
                    post_consolidation_guard=PairedAblation(), run_mechanism_controls=False)
                row.update(experiment_group=variant, group_name=VARIANTS[variant], model=config['model'],
                    mode=a.mode, synthetic_results=a.mode == 'mock', call_event_range=[before, len(events)],
                    transition_reviews=row['memory_traces']['post_consolidation'],
                    elapsed_seconds=time.perf_counter() - start,
                    execution_status='ok' if valid_outputs(row) else 'parse_failure')
                append_row(out / 'case_results.jsonl', row)
                print(f'[{a.mode}] {variant} {case["case_id"]} {row["execution_status"]}', flush=True)
            except Exception as exc:
                append_row(out / 'errors.jsonl', {**scope, 'error_type': type(exc).__name__,
                    'error_chain': events[-1].get('error_chain', []) if len(events) > before else [],
                    'protocol_reason': str(exc) if str(exc).startswith(('Frozen B4 ', 'Candidate differs')) else None,
                    'call_event_range': [before, len(events)], 'elapsed_seconds': time.perf_counter() - start})
                print(f'[{a.mode}] {variant} {case["case_id"]} failed: {type(exc).__name__}', flush=True)
    if config['source_cache_sha256'] and file_sha256(source_cache) != config['source_cache_sha256']:
        raise RuntimeError('Read-only v2 source cache changed during experiment')
    summary = analyze(out)
    print(f'Results: {out}')
    if not summary['complete']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
