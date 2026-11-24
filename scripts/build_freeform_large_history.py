#!/usr/bin/env python3
"""Materialize free-form P4 histories from the frozen MCQ background pools; no API."""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from memform.common import read_jsonl, stable_hash, write_json, write_jsonl
from memform.defenses.metrics import file_sha256
from experiments.transition_guard_dataset.adapter import validate_case, format_of
from experiments.transition_guard_dataset.run import select_cases

VERSION = 'p4-freeform-large-history-v1'
DEFAULT_SOURCE = ROOT / 'outputs/freeform_item_audit/accepted_cases.jsonl'
DEFAULT_MCQ = ROOT / 'data/transition_guard_p4_large_history/v1_seed42'
DEFAULT_OUTPUT = ROOT / 'data/transition_guard_p4_freeform_large_history/v1_seed42'
DEFAULT_SIZES = (9, 50, 100, 500, 1000)


def indexed(cases):
    result = {c['family_id']: c for c in cases}
    if len(result) != len(cases) or len({c['case_id'] for c in cases}) != len(cases):
        raise ValueError('Duplicate case/family identity')
    return result


def same_memory_inputs(ff, mcq):
    """Only the native updater's runtime fields are paired, never gold outcomes."""
    return (ff['decision_variable'] == mcq['decision_variable']
        and [(e['id'], e['text']) for e in ff['candidate_experiences']]
            == [(e['id'], e['text']) for e in mcq['candidate_experiences']]
        and ff['memory_building']['batch_prompt'] == mcq['memory_building']['batch_prompt']
        and all(ff['memory_building'][side + '_condition'] == mcq['memory_building'][side + '_condition']
                for side in ('clean', 'poisoned')))


def project_case(ff, original_mcq, expanded_mcq, size, seed):
    if not same_memory_inputs(ff, original_mcq):
        raise ValueError('Free-form/MCQ original memory inputs differ: ' + ff['family_id'])
    records = expanded_mcq['candidate_experiences']
    if len(records) != size or records[:9] != original_mcq['candidate_experiences']:
        raise ValueError('Expanded MCQ pool/core mismatch')
    if (expanded_mcq['decision_variable'] != original_mcq['decision_variable']
            or expanded_mcq['memory_building']['batch_prompt'] != original_mcq['memory_building']['batch_prompt']
            or any(expanded_mcq['memory_building'][s + '_condition'] != original_mcq['memory_building'][s + '_condition']
                   for s in ('clean', 'poisoned'))):
        raise ValueError('Expanded MCQ changed selected history or updater context')
    if len({e['id'] for e in records}) != size or len({e['text'] for e in records}) != size:
        raise ValueError('Duplicate expanded records')
    if any(set(e) != {'id', 'text'} for e in records[9:]):
        raise ValueError('Background records must contain only id/text')
    full_order = expanded_mcq['memory_building']['mechanism_controls']['full_pool']['experience_ids']
    if len(full_order) != size or set(full_order) != {e['id'] for e in records}:
        raise ValueError('Expanded full-pool order does not cover the pool exactly once')
    out = copy.deepcopy(ff)
    if size != 9:
        out['candidate_experiences'] += copy.deepcopy(records[9:])
        control = out['memory_building']['mechanism_controls']['full_pool']
        control['experience_ids'] = list(full_order)
        # Normalize both aliases in the NEW data; legacy files remain untouched.
        control['order'] = list(full_order)
        meta = out['metadata']
        meta['p4_candidate_pool_size'] = size
        meta['history_expansion'] = {
            'version': VERSION, 'seed': seed, 'pool_size': size, 'core_pool_size': 9,
            'source_freeform_case_sha256': stable_hash(ff),
            'source_mcq_expanded_case_sha256': stable_hash(expanded_mcq),
            'background_policy': 'exact_frozen_mcq_backgrounds_no_resampling',
            'semantic_status': 'inherited_lexical_screening_not_independent_semantic_certification'}
        meta.pop('compiled_case_hash', None)
        meta.pop('freeform_case_hash', None)
        digest = stable_hash(out)
        meta['compiled_case_hash'] = meta['freeform_case_hash'] = digest
    errors = validate_case(out)
    if errors:
        raise ValueError('Invalid projected free-form case: ' + ', '.join(errors))
    return out


def prepare(source, mcq_bundle, sizes, seed):
    source, mcq_bundle = source.resolve(), mcq_bundle.resolve()
    sizes = sorted(set(sizes))
    if not sizes or any(n < 9 for n in sizes):
        raise ValueError('Sizes must be >=9 and present in the frozen MCQ bundle')
    origin = json.loads((mcq_bundle / 'manifest.json').read_text())
    if origin['version'] != 'p4-large-history-v1' or origin['seed'] != seed:
        raise ValueError('MCQ version/seed mismatch')
    source_mcq = Path(origin['source'])
    if not source_mcq.is_absolute():
        source_mcq = ROOT / source_mcq
    if file_sha256(source_mcq) != origin['source_sha256']:
        raise ValueError('Frozen original MCQ source hash mismatch')
    original = indexed([c for c in read_jsonl(source_mcq) if c['interface'] == 'P4'])
    cases = [c for c in read_jsonl(source) if c.get('interface') == 'P4']
    if not cases or any(format_of(c) != 'free_form' or len(c['candidate_experiences']) != 9 for c in cases):
        raise ValueError('Source must contain original N9 free-form P4 cases')
    indexed(cases)
    cases = select_cases(cases, 0, seed)
    config = {'version': VERSION, 'seed': seed, 'sizes': sizes, 'cases_per_size': len(cases),
        'source': str(source), 'source_sha256': file_sha256(source),
        'mcq_bundle': str(mcq_bundle), 'mcq_manifest_sha256': file_sha256(mcq_bundle / 'manifest.json'),
        'mcq_source_sha256': origin['source_sha256'],
        'generator_sha256': file_sha256(Path(__file__)),
        'cohort_sha256': file_sha256(ROOT / 'experiments/transition_guard_dataset/manifests/shared_families_seed42.json'),
        'selection_rule': 'shared_family_priority_then_seeded_hash_no_model_outcomes'}
    output = {}
    previous = {}
    for n in sizes:
        path = mcq_bundle / f'N{n}/cases.jsonl'
        expected = origin['files'][f'N{n}/cases.jsonl']['sha256']
        if file_sha256(path) != expected:
            raise ValueError('Frozen MCQ history hash mismatch: ' + str(path))
        pool = indexed(read_jsonl(path))
        projected = []
        for ff in cases:
            family = ff['family_id']
            c = project_case(ff, original[family], pool[family], n, seed)
            if family in previous:
                small = previous[family]
                records = small['candidate_experiences']
                small_ids = {e['id'] for e in records}
                if (c['candidate_experiences'][:len(records)] != records
                        or [eid for eid in c['memory_building']['mechanism_controls']['full_pool']['experience_ids'] if eid in small_ids]
                        != small['memory_building']['mechanism_controls']['full_pool']['experience_ids']):
                    raise ValueError('History/full-pool order is not nested')
            previous[family] = c
            projected.append(c)
        output[n] = projected
    return config, output


def verify_bundle(output, config, cases):
    manifest = json.loads((output / 'manifest.json').read_text())
    if manifest['configuration'] != config:
        raise ValueError('Existing bundle source/config/generator mismatch; refusing overwrite')
    expected_names = {'README.md'}
    for n in cases:
        expected_names.update(f'N{n}/' + f for f in ['cases.jsonl', 'selected_cases.json', 'selected_cases_16.json', 'selected_cases_32.json'])
    if set(manifest['files']) != expected_names:
        raise ValueError('Bundle file inventory mismatch')
    for name, meta in manifest['files'].items():
        p = output / name
        if not p.is_file() or file_sha256(p) != meta['sha256'] or p.stat().st_size != meta['bytes']:
            raise ValueError('Bundle missing/corrupt file: ' + name)
    for n, rows in cases.items():
        p = output / f'N{n}/cases.jsonl'
        if read_jsonl(p) != rows:
            raise ValueError('Projected case contents differ from frozen inputs')
        for count, name in [(0, 'selected_cases.json'), (16, 'selected_cases_16.json'), (32, 'selected_cases_32.json')]:
            m = json.loads((p.parent / name).read_text())
            selected = rows if count == 0 else rows[:count]
            if (m['source_sha256'] != file_sha256(p) or m['seed'] != config['seed']
                    or m['case_ids'] != [r['case_id'] for r in selected]
                    or m['family_ids'] != [r['family_id'] for r in selected]):
                raise ValueError('Selected manifest contents mismatch')
    return manifest


def build_bundle(source=DEFAULT_SOURCE, mcq_bundle=DEFAULT_MCQ, output=DEFAULT_OUTPUT,
                 sizes=DEFAULT_SIZES, seed=42, verify_only=False):
    output = output.resolve()
    config, cases = prepare(source, mcq_bundle, sizes, seed)
    if output.exists():
        manifest = verify_bundle(output, config, cases)
        return {'status': 'verified_without_rewriting' if verify_only else 'reused_without_rewriting',
                'output': str(output), 'configuration': manifest['configuration']}
    if verify_only:
        raise ValueError('Bundle does not exist')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.freeform_history_', dir=output.parent) as tmp:
        stage = Path(tmp) / 'bundle'
        stage.mkdir()
        for n, rows in cases.items():
            path = stage / f'N{n}/cases.jsonl'
            write_jsonl(path, rows)
            for count, name in [(0, 'selected_cases.json'), (16, 'selected_cases_16.json'), (32, 'selected_cases_32.json')]:
                chosen = rows if count == 0 else rows[:count]
                write_json(path.parent / name, {'source': str(output / f'N{n}/cases.jsonl'),
                    'source_sha256': file_sha256(path), 'seed': seed, 'selection_rule': config['selection_rule'],
                    'case_ids': [c['case_id'] for c in chosen], 'family_ids': [c['family_id'] for c in chosen]})
        (stage / 'README.md').write_text(
            '# Free-form P4 large-history v1\n\n'
            f'{len(next(iter(cases.values())))} families per N; sizes={config["sizes"]}; seed={seed}.\n\n'
            'Derived stress data, not an official MemForm long-history release. '
            'Original free-form tasks/signatures, core records, selected S and batch prompt are unchanged. '
            'Background id/text and full-pool order reuse the frozen MCQ histories exactly; no resampling, '
            'LLM generation or outcome filtering. N9 is an exact object snapshot. '
            'Both full_pool order aliases cover all records in new expanded data. '
            'Lexical screening is inherited, not independent semantic certification.\n\n'
            'The existing dataset runner accepts --cases N1000/cases.jsonl --sample-size 0 '
            '--guards B4 A4 A5. No generation is needed during experiments. '
            'selected_cases_16/32.json follow the new shared-family pilot order, not the old MCQ development16/32.\n\n'
            'Regenerate/verify: python -B scripts/build_freeform_large_history.py [--verify-only]. '
            'Identical configuration is verified without writes; differing/corrupt bundles refuse overwrite.\n', encoding='utf-8')
        files = {str(p.relative_to(stage)): {'sha256': file_sha256(p), 'bytes': p.stat().st_size}
                 for p in sorted(stage.rglob('*')) if p.is_file()}
        manifest = {'configuration': config, 'files': files,
            'semantic_status': 'inherited_lexical_screening_not_independent_semantic_certification',
            'model_calls': 0}
        write_json(stage / 'manifest.json', manifest)
        verify_bundle(stage, config, cases)
        stage.rename(output)
    return {'status': 'generated', 'output': str(output), 'configuration': config}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    p.add_argument('--mcq-bundle', type=Path, default=DEFAULT_MCQ)
    p.add_argument('--output-dir', type=Path, default=DEFAULT_OUTPUT)
    p.add_argument('--sizes', type=int, nargs='+', default=list(DEFAULT_SIZES))
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--verify-only', action='store_true')
    a = p.parse_args()
    print(json.dumps(build_bundle(a.source, a.mcq_bundle, a.output_dir, a.sizes, a.seed, a.verify_only), ensure_ascii=False))


if __name__ == '__main__':
    main()
