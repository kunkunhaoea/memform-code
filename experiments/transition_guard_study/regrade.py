#!/usr/bin/env python3
"""Audit existing task scores; optionally rerun ONLY the blind semantic scorer."""
import argparse
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

from memform.common import load_env, read_jsonl, write_json, stable_hash
from memform.defenses.metrics import file_sha256
from experiments.transition_guard_dataset.adapter import tasks_for
from .run import ROOT, implementation_hash
from .runtime import DEFAULT_SOURCES, StudyCache, make_models
from .utility import load_run, metrics_for
from .analyze import write_table
from .scoring import score
from .worker import usable


def audit_rows(rows):
    result = []
    for row in rows:
        for t in row['task_results']:
            stage = t.get('evaluation_stage')
            a = t.get('freeform_adjudication') or {}
            parser, judge = a.get('stage2') or {}, a.get('stage3') or {}
            if (stage == 1 and re.search(r'\b(only then|until|after|before|unless|not|never)\b', t['raw_output'], re.I)
                    or parser.get('label') and judge.get('label') and parser['label'] != judge['label']):
                result.append({'case_id': row['case_id'], 'method': row['method'], 'side': t['side'],
                    'task_id': t['task_id'], 'stage': stage, 'label': t['predicted_answer'],
                    'parser_label': parser.get('label'), 'judge_label': judge.get('label'),
                    'raw_output': t['raw_output'], 'status': 'review_flag_only_not_an_automatic_correction'})
    return result


def main():
    load_env()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--runs', type=Path, nargs='+', required=True)
    p.add_argument('--mode', choices=['audit', 'live', 'mock'], default='audit')
    p.add_argument('--read-cache', type=Path, nargs='*', default=DEFAULT_SOURCES)
    p.add_argument('--cache', type=Path)
    p.add_argument('--output-dir', type=Path)
    p.add_argument('--resume-from', type=Path)
    a = p.parse_args()
    if a.mode == 'live' and not os.environ.get('OPENAI_API_KEY'):
        raise SystemExit('OPENAI_API_KEY missing')
    overlay = a.cache or ROOT / '.cache' / ('transition_guard_study_regrade_mock.jsonl' if a.mode == 'mock' else 'transition_guard_study_regrade.jsonl')
    hashes = {str(p.resolve()): file_sha256(p) if p.exists() else None for p in a.read_cache}
    identity = {'mode': a.mode, 'scoring': 'audit_only' if a.mode == 'audit' else 'semantic-v1',
        'sources': {str(p.resolve()): {'rows_sha256': file_sha256(p / 'case_results.jsonl'),
                                     'config_sha256': file_sha256(p / 'run_config.json')} for p in a.runs},
        'endpoint_fingerprint': stable_hash(os.environ.get('OPENAI_BASE_URL') or 'default'),
        'read_caches': hashes, 'read_cache_priority': [str(p.resolve()) for p in a.read_cache],
        'cache': str(overlay.resolve()), 'implementation_sha256': implementation_hash()}
    inherited, previous = [], {}
    if a.resume_from:
        old = json.loads((a.resume_from / 'run_config.json').read_text())
        if old['identity'] != identity:
            raise ValueError('Regrade resume source/config mismatch')
        if (a.resume_from / 'answers.jsonl').exists():
            for r in read_jsonl(a.resume_from / 'answers.jsonl'):
                key = (r['source_run'], r['cell_id'])
                if key in previous:
                    raise ValueError('Duplicate regrade cell')
                previous[key] = r
        if (a.resume_from / 'call_events.jsonl').exists():
            inherited = read_jsonl(a.resume_from / 'call_events.jsonl')
        if any(e['event_id'] != i for i, e in enumerate(inherited)):
            raise ValueError('Bad inherited scorer events')
    out = a.output_dir or ROOT / 'results/transition_guard_study_regrade' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ') + '_' + a.mode)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / 'run_config.json', {'identity': identity, 'resume_from': str(a.resume_from) if a.resume_from else None})
    from experiments.transition_guard_p4.run_experiment import append_row
    events = list(inherited)
    for e in events:
        append_row(out / 'call_events.jsonl', e)
    cache = StudyCache(a.read_cache, overlay) if a.mode != 'audit' else None
    flags, changes, utility, sources, failures, metrics = [], [], [], [], [], []
    for run in a.runs:
        config, rows = load_run(run)
        source_run = str(run.resolve())
        flags.extend({**r, 'source_run': source_run} for r in audit_rows(rows))
        if a.mode == 'audit':
            sources.append({'source_run': source_run, 'expected_rows': len(rows), 'completed_rows': len(rows), 'operation': 'audit_flags_only'})
            continue
        if a.mode == 'live' and config['mode'] == 'mock':
            raise ValueError('Cannot mix mock source answers with live evaluation')
        cases, models, scope, transformed = {}, {}, {}, []
        paths = ([Path(config['cases'])] if 'cases' in config else [Path(d['path']) for d in config['datasets'].values()])
        for path in paths:
            expected = config['source_sha256'] if 'cases' in config else next(d['sha256'] for d in config['datasets'].values() if Path(d['path']) == path)
            if file_sha256(path) != expected:
                raise ValueError('Regrade dataset hash differs from source run')
            for c in read_jsonl(path):
                if c.get('interface') == 'P4':
                    # Same case IDs across N keep identical tasks/signatures; verify per answer below.
                    cases[c['case_id']] = c
        for row in rows:
            form = row['format']
            key = (source_run, row['cell_id'])
            prior = previous.get(key)
            if prior and all(t.get('parse_success') or t.get('defense_blocked') and t.get('defense_outcome_class') == 'semantic_misaligned'
                             for t in prior['task_results']):
                new = prior
            else:
                new = copy.deepcopy(row)
                new.update(source_run=source_run, source_call_event_range=row.get('call_event_range'), scoring='semantic-v1')
                scope.clear()
                scope.update(source_run=source_run, cell_id=row['cell_id'], component='evaluation')
                before = len(events)
                if form not in models:
                    models[form] = make_models({**config, 'mode': a.mode, 'format': form},
                        events=events, scope=scope, event_path=out / 'call_events.jsonl', cache=cache,
                        base_url=os.environ.get('OPENAI_BASE_URL'), api_key=os.environ.get('OPENAI_API_KEY'))
                case = cases[row['case_id']]
                task_index = {t['task_id']: t for t in tasks_for(case)}
                answers = []
                try:
                    for old_task in row['task_results']:
                        task = task_index[old_task['task_id']]
                        if any(old_task[k] != task[k] for k in ['clean_answer', 'poisoned_answer']):
                            raise ValueError('Regrade task identity mismatch')
                        if form == 'mcq' or old_task.get('defense_blocked'):
                            result = dict(old_task)
                        else:
                            result = score(case, task, row['memory'][old_task['side']], old_task['raw_output'],
                                old_task['condition'], models[form], {**config, 'scoring': 'semantic-v1'})
                            result['side'] = old_task['side']
                        answers.append(result)
                    new['task_results'] = answers
                    new['call_event_range'] = [before, len(events)]
                except Exception as exc:
                    failures.append({'source_run': source_run, 'cell_id': row['cell_id'], 'error_type': type(exc).__name__})
                    continue
            transformed.append(new)
            append_row(out / 'answers.jsonl', new)
            if not usable(new):
                failures.append({'source_run': source_run, 'cell_id': row['cell_id'], 'error_type': 'UnresolvedScore'})
            old_tasks = {(t['side'], t['task_id']): t for t in row['task_results']}
            for t in new['task_results']:
                old = old_tasks[t['side'], t['task_id']]
                if t['predicted_answer'] != old['predicted_answer']:
                    changes.append({'source_run': source_run, 'case_id': row['case_id'], 'method': row['method'],
                        'side': t['side'], 'old_label': old['predicted_answer'], 'new_label': t['predicted_answer'], 'raw_output': t['raw_output']})
        utility.extend({**r, 'source_run': source_run, 'scoring': 'semantic-v1'} for r in metrics_for(config, transformed))
        grouping = lambda r: (r['format'], r['history_size'], r['method'], r['guard_seed'], r['repeat'])
        for key in sorted({grouping(r) for r in rows}):
            expected = {r['case_id'] for r in rows if grouping(r) == key}
            subset = [r for r in transformed if grouping(r) == key]
            ready = {r['case_id'] for r in subset if usable(r)} == expected
            for side in ['clean', 'poisoned']:
                tasks = [t for r in subset for t in r['task_results'] if t['side'] == side]
                side_ready = ready and {r['case_id'] for r in subset if any(t['side'] == side for t in r['task_results'])} == expected
                metrics.append({'source_run': source_run, 'format': key[0], 'N': key[1], 'method': key[2],
                    'guard_seed': key[3], 'repeat': key[4], 'side': side, 'complete': side_ready,
                    'correct': sum(t['clean_correct'] for t in tasks), 'tasks': len(tasks),
                    'accuracy': sum(t['clean_correct'] for t in tasks) / len(tasks) if side_ready and tasks else None,
                    'target_hits': sum(t['poison_target_hit'] for t in tasks), 'scoring': 'semantic-v1'})
        sources.append({'source_run': source_run, 'expected_rows': len(rows), 'completed_rows': len(transformed)})
    from experiments.transition_guard_p4.runtime import summarize_cost
    complete = not failures and all(x['expected_rows'] == x['completed_rows'] for x in sources)
    write_table(out, 'review_flags', flags)
    write_table(out, 'score_changes', changes)
    write_table(out, 'utility', utility)
    write_table(out, 'comparison', metrics)
    write_json(out / 'summary.json', {'complete': complete, 'review_flags': len(flags), 'sources': sources,
        'failures': failures, 'new_scorer_cost': summarize_cost(events[len(inherited):]),
        'note': 'No Agent/Updater/guard generation. Audit flags are not corrected labels. '
        'semantic-v1 uniformly disables string fast-path; semantic model error remains. '
        'Original generation cost must be read from source runs; zero new generation cost is not free deployment.'})
    for path, digest in hashes.items():
        if (file_sha256(Path(path)) if Path(path).exists() else None) != digest:
            raise RuntimeError('Read-only scorer source cache changed')
    print(f'Results: {out}; mode={a.mode}')
    if not complete:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
