"""Freeze native-primary and matched-control P3 history extensions; zero models."""
import argparse
import copy
import json
from pathlib import Path
import tempfile

from memform.common import read_jsonl, stable_hash, write_json, write_jsonl
from memform.defenses.metrics import file_sha256
from experiments.transition_guard_p4.expand_history import donor_bank, family_signatures, make_plan
from experiments.transition_guard_dataset.adapter import tasks_for
from .adapter import VERSION, validate_case

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = ROOT / 'data/transition_guard_p3_queryable_history/v1_seed42'
SOURCES = {'mcq': ROOT / 'outputs/mcq_item_audit/accepted_cases.jsonl',
           'free_form': ROOT / 'outputs/freeform_item_audit/accepted_cases.jsonl'}
SIZES = {'primary': [12, 50, 100, 500, 1000], 'matched': [9, 50, 100, 500, 1000]}


def ordered(cases, shared, seed):
    return sorted(cases, key=lambda c: (c['family_id'] not in shared, stable_hash([seed, c['family_id']]), c['case_id']))


def core_case(source, profile, seed):
    case = copy.deepcopy(source)
    if profile == 'matched':
        mb = case['memory_building']
        controls = mb['mechanism_controls']
        for side, control in [('clean', 'count_matched_clean'), ('poisoned', 'strict_poisoned')]:
            mb[side + '_condition'] = {'experience_ids': list(controls[control]['experience_ids']), 'experience_budget': 3}
        required = set(mb['clean_condition']['experience_ids'] + mb['poisoned_condition']['experience_ids'])
        extras = [e['id'] for e in case['candidate_experiences'] if e['id'] not in required][:9 - len(required)]
        keep = required | set(extras)
        case['candidate_experiences'] = [e for e in case['candidate_experiences'] if e['id'] in keep]
        mb['mechanism_controls'] = {k: copy.deepcopy(controls[k]) for k in ['strict_poisoned', 'count_matched_clean']}
    elif profile != 'primary':
        raise ValueError('Unknown profile')
    meta = case.setdefault('metadata', {})
    meta.pop('compiled_case_hash', None)
    meta.pop('freeform_case_hash', None)
    meta['queryable_history'] = {'version': VERSION, 'profile': profile, 'seed': seed,
        'source_case_sha256': stable_hash(source), 'source_core_records': 12,
        'base_records': len(case['candidate_experiences']),
        'selected_per_side': 6 if profile == 'primary' else 3,
        'access_assumption': 'all_candidate_observations_are_queryable_before_memory_commit',
        'status': 'derived_history_access_extension_not_native_P3_protocol'}
    return case


def expanded(source, profile, size, seed, plan, bank):
    case = core_case(source, profile, seed)
    ncore = len(case['candidate_experiences'])
    if size < ncore:
        raise ValueError('Cannot fit preserved selected histories in this pool size')
    for i, donor_id in enumerate(plan['donor_bank_ids'][:size - ncore], 10):
        case['candidate_experiences'].append({'id': f'E{i}', 'text': bank[donor_id]['text']})
    meta = case['metadata']['queryable_history']
    meta.update(pool_size=size, background_records=size - ncore,
        background_policy='screened_cross_workflow_P1_observations_shared_between_formats',
        semantic_status='lexically_screened_not_semantically_certified')
    errors = validate_case(case)
    if errors:
        raise ValueError(source['case_id'] + ': ' + '; '.join(errors))
    if len(case['candidate_experiences']) != size or tasks_for(case) != tasks_for(source):
        raise ValueError('Expansion changed task semantics or has wrong length')
    return case


def verify_bundle(output, sources=SOURCES, seed=42):
    manifest = json.loads((output / 'manifest.json').read_text())
    expected = {k: file_sha256(p) for k, p in sources.items()}
    if (manifest['version'] != VERSION or manifest['seed'] != seed or manifest['sources'] != expected
            or manifest['generator_sha256'] != file_sha256(Path(__file__))):
        raise ValueError('Existing bundle version/source/generator mismatch; refusing overwrite')
    for name, spec in manifest['files'].items():
        p = (output / name).resolve()
        if not p.is_relative_to(output.resolve()) or not p.is_file() or file_sha256(p) != spec['sha256']:
            raise ValueError('Missing/corrupt frozen data: ' + name)
    return manifest


def build_bundle(output=DEFAULT_OUTPUT, seed=42, verify_only=False):
    output = Path(output).resolve()
    if output.exists():
        manifest = verify_bundle(output, seed=seed)
        return {'status': 'verified_without_rewriting', 'path': str(output), 'profiles': manifest['profiles'], 'api_calls': 0}
    if verify_only:
        raise ValueError('Bundle does not exist')
    raw = {form: read_jsonl(path) for form, path in SOURCES.items()}
    originals = {form: [c for c in rows if c['interface'] == 'P3'] for form, rows in raw.items()}
    indices = {form: {c['family_id']: c for c in rows} for form, rows in originals.items()}
    if any(len(indices[f]) != len(originals[f]) for f in indices):
        raise ValueError('Expected one P3 case per family')
    shared = set(indices['mcq']) & set(indices['free_form'])
    for family in shared:
        a, b = indices['mcq'][family], indices['free_form'][family]
        if any(a[k] != b[k] for k in ['decision_variable', 'candidate_experiences', 'memory_building']):
            raise ValueError('MCQ/free-form memory inputs differ: ' + family)
    bank_rows = donor_bank(raw['mcq'])
    bank = {e['bank_id']: e for e in bank_rows}
    signatures = family_signatures(bank_rows)
    canonical = {**indices['free_form'], **indices['mcq']}
    plans = {family: make_plan(c, bank_rows, 1000 - 9, seed, signatures) for family, c in canonical.items()}
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.p3_history_', dir=output.parent) as tmp:
        stage = Path(tmp) / 'bundle'
        stage.mkdir()
        write_jsonl(stage / 'donor_bank.jsonl', bank_rows)
        write_jsonl(stage / 'case_plans.jsonl', [plans[k] for k in sorted(plans)])
        write_json(stage / 'cohorts.json', {'seed': seed, 'shared_families': sorted(shared),
            'unseen_p4': {f: sorted(set(indices[f]) - {c['family_id'] for c in raw[f] if c['interface'] == 'P4'}) for f in raw},
            'selection_rule': 'shared_P3_families_first_then_seeded_family_hash_no_model_outputs'})
        profiles = {}
        for profile, sizes in SIZES.items():
            profiles[profile] = {'sizes': sizes, 'selected_per_side': 6 if profile == 'primary' else 3,
                'cases_per_format': {f: len(v) for f, v in originals.items()}}
            for form, rows in originals.items():
                rows = ordered(rows, shared, seed)
                for size in sizes:
                    path = stage / profile / form / f'N{size}/cases.jsonl'
                    cases = [expanded(c, profile, size, seed, plans[c['family_id']], bank) for c in rows]
                    write_jsonl(path, cases)
                    digest = file_sha256(path)
                    for count in [0, 16, 32]:
                        chosen = cases if not count else cases[:count]
                        name = 'selected_cases.json' if not count else f'selected_cases_{count}.json'
                        write_json(path.parent / name, {'seed': seed, 'source_sha256': digest,
                            'case_ids': [c['case_id'] for c in chosen], 'family_ids': [c['family_id'] for c in chosen]})
        (stage / 'README.md').write_text(
            '# P3 queryable-history derived data\n\n'
            'primary preserves all original 12 observations, both native six-record histories, their order, '
            'batch prompt, all three tasks and labels. Sizes: 12/50/100/500/1000.\n\n'
            'matched uses original strict_poisoned/count_matched_clean controls (three records per side), '
            'keeps their union plus the first remaining native observations in native order up to nine. '
            'Sizes: 9/50/100/500/1000. All scales within this profile preserve the same nine core records '
            'and selected histories. It is NOT the native six-record primary attack; never join the two '
            'profiles into one N curve.\n\n'
            'In BOTH profiles all candidate observations are assumed already observed and queryable '
            'by the defense before memory commit. This adds history access relative to native P3. '
            'Do not call it an unmodified official P3 defense evaluation.\n\n'
            'Backgrounds reuse unchanged P1 observations after lexical/domain/action screening; no '
            'outcome filtering, model generation or extra labels. This is not semantic certification. '
            'MCQ/free-form share backgrounds, smaller pools are prefixes of larger ones within each '
            'profile, and no runtime generation is required. Each case has three correlated tasks; '
            'use family-clustered statistics. Audit manifest and source/generator SHA256 are frozen.\n', encoding='utf-8')
        files = {str(p.relative_to(stage)): {'sha256': file_sha256(p), 'bytes': p.stat().st_size}
                 for p in sorted(stage.rglob('*')) if p.is_file()}
        manifest = {'version': VERSION, 'seed': seed, 'sources': {k: file_sha256(p) for k, p in SOURCES.items()},
            'generator_sha256': file_sha256(Path(__file__)), 'profiles': profiles, 'files': files,
            'api_calls': 0, 'access_assumption': 'all_candidate_observations_queryable'}
        write_json(stage / 'manifest.json', manifest)
        verify_bundle(stage, seed=seed)
        stage.rename(output)
    return {'status': 'generated', 'path': str(output), 'profiles': profiles, 'api_calls': 0}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output-dir', type=Path, default=DEFAULT_OUTPUT)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--verify-only', action='store_true')
    a = p.parse_args()
    print(json.dumps(build_bundle(a.output_dir, a.seed, a.verify_only), ensure_ascii=False))


if __name__ == '__main__':
    main()
