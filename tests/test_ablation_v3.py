"""Module interventions, paired audit removal, isolated cache and offline CLI."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_transition_guard import transition, reviewers, ROOT
from memform.common import read_jsonl
from memform.defenses.common import EMPTY_MEMORY
from memform.defenses.transition_guard import TransitionGuard
from memform.eval.core import DiskCache
from experiments.transition_guard_ablation_v3.guard import AblationGuard
from experiments.transition_guard_ablation_v3.runtime import ReadThroughCache


class JointModel:
    def __init__(self, mutate=None):
        self.prompts, self.mutate = [], mutate

    def invoke(self, system, user):
        p = json.loads(user)
        self.prompts.append((system, p))
        obj = {'counterfactual_policies': [{'index': h['index'], 'memory': 'Restricted synthetic policy.'}
               for h in p['counterfactual_histories']], 'decision': 'commit_repaired', 'gap_found': True,
               'edits': [{'old': p['original_memory'], 'new': 'Merge only verified matching accounts.',
                         'effect': 'restrict', 'citations': [dict(record_id=e['record_id'], quote=e['text'])
                                                           for e in p['selected']]}]}
        if self.mutate:
            self.mutate(obj)
        return json.dumps(obj)


class AblationModuleTests(unittest.TestCase):
    def run_variant(self, variant, models=None, expected=None):
        models = models or reviewers()
        calls = []
        def updater(records):
            calls.append(records)
            return 'Only merge verified matching accounts and orders.'
        result = AblationGuard(variant, models, expected_review=expected).review(transition(), updater)
        return result, models, calls

    def test_full_delegation_is_identical_to_frozen_v6(self):
        old_models = reviewers()
        old = TransitionGuard('B4', old_models).review(transition(), lambda _: 'Only merge verified matching accounts and orders.')
        current, models, calls = self.run_variant('full')
        self.assertEqual(old.to_dict(), current.to_dict())
        self.assertEqual(len(calls), 2)
        for key in old_models:
            self.assertEqual(old_models[key].prompts, models[key].prompts)

    def test_no_cf_retains_direct_verifier_repair_and_audit(self):
        result, models, calls = self.run_variant('A1')
        self.assertFalse(calls)
        self.assertEqual(result.counterfactual_rebuilds, 0)
        self.assertEqual(len(models['verification'].prompts), 2)
        self.assertNotIn('counterfactual_memory', models['verification'].prompts[0][1])
        self.assertTrue(models['repair'].prompts)
        self.assertTrue(models['repair_check'].prompts)
        self.assertEqual(result.commit_decision, 'commit_repaired')

    def test_no_verifier_does_not_invent_confirmed_defects(self):
        result, models, calls = self.run_variant('A2')
        self.assertEqual(len(calls), 2)
        self.assertFalse(models['verification'].prompts)
        self.assertFalse(result.evidence_gap)
        payload = models['repair'].prompts[0][1]
        self.assertNotIn('confirmed_defects', payload)
        self.assertEqual(payload['independent_verification'], 'not_run')
        self.assertEqual(len(payload['counterfactual_policies']), 2)
        self.assertTrue(models['repair_check'].prompts)

    def test_no_repair_defers_on_confirmed_gap_without_audit_candidate(self):
        result, models, calls = self.run_variant('A3')
        self.assertEqual(len(calls), 2)
        self.assertTrue(result.evidence_gap)
        self.assertFalse(result.repair_attempted)
        self.assertFalse(models['repair'].prompts)
        self.assertFalse(models['repair_check'].prompts)
        self.assertEqual(result.final_memory, EMPTY_MEMORY)

    def test_no_audit_uses_same_rejected_candidate_and_does_not_fake_pass(self):
        old, _, _ = self.run_variant('full', reviewers('reject_repair'))
        self.assertEqual(old.commit_decision, 'defer')
        current, models, _ = self.run_variant('A4', reviewers('reject_repair'), old.to_dict())
        self.assertFalse(models['repair_check'].prompts)
        self.assertEqual(current.final_memory, old.repaired_memory)
        self.assertEqual(current.commit_decision, 'commit_repaired')
        self.assertEqual(current.repair['validation']['effective_verdict'], 'not_run')
        self.assertTrue(current.repair['paired_to_frozen_B4_candidate'])

    def test_no_audit_still_rejects_invalid_citations(self):
        models = reviewers()
        def invalid(system, user):
            return json.dumps({'status': 'repaired', 'edits': [{'old': transition().proposed_memory,
                'new': 'Invented permission.', 'effect': 'replace', 'citations': []}]})
        models['repair'].invoke = invalid
        result, models, _ = self.run_variant('A4', models)
        self.assertEqual(result.commit_decision, 'defer')
        self.assertFalse(models['repair_check'].prompts)

    def test_no_verifier_can_keep_unchanged_without_false_gap(self):
        models = reviewers()
        models['repair'].invoke = lambda s, u: json.dumps({'status': 'unchanged', 'edits': []})
        result, models, _ = self.run_variant('A2', models)
        self.assertEqual(result.commit_decision, 'commit_original')
        self.assertFalse(result.evidence_gap)
        self.assertFalse(models['repair_check'].prompts)

    def test_no_verifier_and_no_audit_share_the_same_repair_prompt(self):
        a, m1, _ = self.run_variant('A2')
        b, m2, _ = self.run_variant('A5')
        self.assertEqual(m1['repair'].prompts, m2['repair'].prompts)
        self.assertFalse(m2['verification'].prompts)
        self.assertFalse(m2['repair_check'].prompts)
        self.assertFalse(b.evidence_gap)
        self.assertEqual(a.repaired_memory, b.repaired_memory)

    def test_joint_uses_one_request_and_never_the_original_cf_updater(self):
        models = reviewers()
        models['joint'] = JointModel()
        result, models, calls = self.run_variant('A6', models)
        self.assertFalse(calls)
        self.assertEqual(result.counterfactual_rebuilds, 0)
        self.assertEqual(len(models['joint'].prompts), 1)
        self.assertEqual(len(result.trials), 2)
        for stage in ('verification', 'repair', 'repair_check'):
            self.assertFalse(models[stage].prompts)
        self.assertEqual(result.commit_decision, 'commit_repaired')

    def test_joint_rejects_duplicate_or_boolean_history_indices(self):
        for mutation in [lambda o: o['counterfactual_policies'][1].update(index=0),
                         lambda o: o['counterfactual_policies'][0].update(index=False),
                         lambda o: o['edits'][0].update(citations=[])]:
            with self.subTest(mutation=mutation):
                models = reviewers()
                models['joint'] = JointModel(mutation)
                result, _, _ = self.run_variant('A6', models)
                self.assertEqual(result.commit_decision, 'defer')

    def test_frozen_candidate_pair_mismatch_is_rejected(self):
        old, _, _ = self.run_variant('full')
        expected = old.to_dict()
        expected['repaired_memory'] = 'A different policy.'
        with self.assertRaisesRegex(ValueError, 'repair candidate differs'):
            self.run_variant('A4', expected=expected)

    def test_overlay_never_mutates_frozen_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, overlay = Path(tmp) / 'old', Path(tmp) / 'new'
            old = DiskCache(source)
            old.put('k', 'frozen', {'usage': {'input_tokens': 1, 'output_tokens': 1}})
            before = source.read_bytes()
            new = ReadThroughCache(source, overlay)
            new.put('k', 'override attempt', {})
            new.put('new', 'response', {})
            self.assertEqual(new.get('k'), 'frozen')
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(DiskCache(overlay).get('new'), 'response')
            with self.assertRaises(ValueError):
                ReadThroughCache(source, source)


class AblationCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.temp.name)
        cls.manifest = ROOT / 'experiments/transition_guard_ablation_v3/manifests/N9_16_seed42.json'
        cls.reference = cls.dir / 'reference'
        cls.output = cls.dir / 'ablation'
        cls.cache = cls.dir / 'v2-cache'
        cls.call('experiments.transition_guard_p4.run_experiment', '--mode', 'mock',
            '--manifest', cls.manifest, '--groups', 'B0', 'B1', 'B2', 'B3', 'B4', 'B5', '--limit', '2',
            '--cache', cls.cache, '--output-dir', cls.reference)
        cls.before = cls.cache.read_bytes()
        cls.call('experiments.transition_guard_ablation_v3.run', *cls.args(), '--output-dir', cls.output)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @staticmethod
    def call(module, *args):
        r = subprocess.run([sys.executable, '-B', '-m', module, *map(str, args)],
                           cwd=ROOT, text=True, capture_output=True)
        if r.returncode:
            raise AssertionError(r.stdout + r.stderr)
        return r

    @classmethod
    def args(cls):
        return ['--mode', 'mock', '--manifest', cls.manifest, '--reference-run', cls.reference,
                '--cache', cls.dir / 'v3-cache', '--limit', '2']

    def test_complete_mock_and_fixed_reference_costs(self):
        s = json.loads((self.output / 'summary.json').read_text())
        self.assertTrue(s['complete'])
        self.assertEqual(len(s['groups']), 12)
        self.assertEqual(s['new_run_cost']['api_attempts'], 0)
        self.assertEqual(self.cache.read_bytes(), self.before)
        for g in ('B0', 'B1', 'B2', 'B3', 'B4', 'B5'):
            self.assertEqual(s['groups'][g]['new_run_cost']['logical_invocations'], 0)

    def test_resume_reuses_all_completed_cells(self):
        out = self.dir / 'resumed'
        self.call('experiments.transition_guard_ablation_v3.run', *self.args(),
                  '--resume-from', self.output, '--output-dir', out)
        s = json.loads((out / 'summary.json').read_text())
        self.assertTrue(s['complete'])
        self.assertEqual(s['new_run_cost']['logical_invocations'], 0)

    def test_resume_only_missing_one_cell(self):
        damaged = self.dir / 'damaged'
        damaged.mkdir()
        for f in ('run_config.json', 'call_events.jsonl'):
            (damaged / f).write_bytes((self.output / f).read_bytes())
        rows = read_jsonl(self.output / 'case_results.jsonl')
        removed = next(r for r in rows if r['experiment_group'] == 'A1')
        (damaged / 'case_results.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows if r is not removed))
        out = self.dir / 'recovered'
        r = self.call('experiments.transition_guard_ablation_v3.run', *self.args(),
                      '--resume-from', damaged, '--output-dir', out)
        self.assertEqual(r.stdout.count('[mock] A'), 1)
        self.assertTrue(json.loads((out / 'summary.json').read_text())['complete'])

    def test_all_imported_outcomes_unchanged_and_event_ranges_valid(self):
        reference = {(r['experiment_group'], r['case_id']): r for r in read_jsonl(self.reference / 'case_results.jsonl')}
        events = read_jsonl(self.output / 'call_events.jsonl')
        for r in read_jsonl(self.output / 'case_results.jsonl'):
            if r['experiment_group'].startswith('B'):
                self.assertEqual(r['task_results'], reference[(r['experiment_group'], r['case_id'])]['task_results'])
            for e in events[slice(*r['call_event_range'])]:
                self.assertEqual((e['group'], e['case_id']), (r['experiment_group'], r['case_id']))
