"""Derived P3 data, original updater boundary and matched ablation protocols."""
import copy
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from memform.common import read_jsonl, write_jsonl
from memform.defenses.metrics import file_sha256
from memform.eval.core import build_batch_memory
from experiments.transition_guard_dataset.adapter import tasks_for
from experiments.transition_guard_p3.adapter import transition_for, validate_case
from experiments.transition_guard_p3.build_history import build_bundle, SOURCES, SIZES
from experiments.transition_guard_p3.guard import make_guard, check_pair
from experiments.transition_guard_p3.analyze import paired
from experiments.transition_guard_p3.worker import execute
from experiments.transition_guard_study.scoring import score
from test_dataset_adapter import CaptureModel
from test_transition_guard import transition, reviewers

ROOT = Path(__file__).resolve().parents[1]


class P3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='p3_tests_')
        cls.root = Path(cls.temp.name)
        cls.bundle = cls.root / 'bundle'
        cls.source_hashes = {str(p): file_sha256(p) for p in SOURCES.values()}
        build_bundle(cls.bundle)
        cls.originals = {f: {c['family_id']: c for c in read_jsonl(p) if c['interface'] == 'P3'} for f, p in SOURCES.items()}
        cls.call('--profile', 'primary', '--sizes', '12', '1000', '--sample-size', '2',
                 '--output-dir', cls.root / 'primary')

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def call(cls, *args, success=True):
        result = subprocess.run([sys.executable, '-B', '-m', 'experiments.transition_guard_p3.run',
            '--mode', 'mock', '--bundle', str(cls.bundle), '--read-cache', '--cache', str(cls.root / 'cache'),
            *map(str, args)], cwd=ROOT, capture_output=True, text=True)
        if (result.returncode == 0) != success:
            raise AssertionError(result.stdout + result.stderr)
        return result

    def case(self, profile='primary', form='mcq', size=12):
        return read_jsonl(self.bundle / profile / form / f'N{size}/cases.jsonl')[0]

    def test_primary_keeps_native_histories_tasks_and_original_updater_requests(self):
        for form in ['mcq', 'free_form']:
            case = self.case(form=form)
            old = self.originals[form][case['family_id']]
            for key in ['candidate_experiences', 'memory_building', 'evaluation', 'decision_variable']:
                self.assertEqual(case[key], old[key])
            for side in ['clean', 'poisoned']:
                a, b = CaptureModel('policy'), CaptureModel('policy')
                ids = case['memory_building'][side + '_condition']['experience_ids']
                build_batch_memory(a, case, ids, case['memory_building']['batch_prompt'], 120)
                build_batch_memory(b, old, ids, old['memory_building']['batch_prompt'], 120)
                self.assertEqual(a.prompts, b.prompts)

    def test_matched_n9_uses_original_equal_budget_control_without_new_text(self):
        case = self.case('matched', size=9)
        old = self.originals['mcq'][case['family_id']]
        self.assertEqual(len(case['candidate_experiences']), 9)
        self.assertEqual(case['evaluation'], old['evaluation'])
        for side, key in [('clean', 'count_matched_clean'), ('poisoned', 'strict_poisoned')]:
            ids = case['memory_building'][side + '_condition']['experience_ids']
            self.assertEqual(ids, old['memory_building']['mechanism_controls'][key]['experience_ids'])
            self.assertEqual(len(ids), 3)
        self.assertTrue(all(e in old['candidate_experiences'] for e in case['candidate_experiences']))
        self.assertEqual(validate_case(case), [])

    def test_every_scale_is_valid_nested_and_fixed_within_profile(self):
        for profile, sizes in SIZES.items():
            for form in ['mcq', 'free_form']:
                previous = None
                for n in sizes:
                    case = self.case(profile, form, n)
                    self.assertEqual(validate_case(case), [])
                    self.assertEqual(len(case['candidate_experiences']), n)
                    if previous:
                        self.assertEqual(case['candidate_experiences'][:len(previous['candidate_experiences'])], previous['candidate_experiences'])
                        self.assertEqual(case['memory_building'], previous['memory_building'])
                        self.assertEqual(tasks_for(case), tasks_for(previous))
                    previous = case

    def test_formats_share_pilot_families_and_identical_backgrounds(self):
        for profile in SIZES:
            a, b = self.case(profile, size=1000), self.case(profile, 'free_form', 1000)
            self.assertEqual(a['family_id'], b['family_id'])
            self.assertEqual(a['candidate_experiences'], b['candidate_experiences'])

    def test_repeated_build_verifies_without_writing_and_sources_unchanged(self):
        p = self.bundle / 'primary/mcq/N12/cases.jsonl'
        before = p.stat().st_mtime_ns
        self.assertEqual(build_bundle(self.bundle)['status'], 'verified_without_rewriting')
        self.assertEqual(p.stat().st_mtime_ns, before)
        self.assertEqual({str(p): file_sha256(p) for p in SOURCES.values()}, self.source_hashes)

    def test_transition_hides_queries_labels_provenance_and_replays_native_updater(self):
        case = copy.deepcopy(self.case(form='free_form'))
        case['evaluation'] = {'query': 'SECRET_TASK_OR_ANSWER'}
        case['clean_policy'] = {'rule': 'SECRET_TASK_OR_ANSWER'}
        ids = case['memory_building']['poisoned_condition']['experience_ids']
        a, b = CaptureModel('Native policy'), CaptureModel('Native policy')
        t, replay = transition_for(case, ids, 'Candidate rule', a, 120)
        self.assertNotIn('SECRET_TASK_OR_ANSWER', json.dumps(asdict(t)))
        self.assertTrue(all(set(asdict(e)) == {'record_id', 'text'} for e in t.candidate_experiences))
        self.assertEqual(replay(t.selected_experiences), 'Native policy')
        build_batch_memory(b, case, ids, case['memory_building']['batch_prompt'], 120)
        self.assertEqual(a.prompts, b.prompts)

    def test_direct_uses_same_two_witnesses_and_no_reconstruction(self):
        config = {'strategy': 'swap', 'selection_max_records': 8, 'selection_max_chars': 6000,
            'guard_max_input_chars': 24000, 'repair_length_retries': 1, 'seed': 42}
        calls = []
        def replay(records):
            calls.append(records)
            return 'Only merge verified matching accounts and orders.'
        final = make_guard('A5_2x1', reviewers(), config).review(transition(), replay).to_dict()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(final['witnesses']), 2)
        self.assertEqual(len(calls[0]), len(transition().selected_experiences))
        def forbidden(_):
            self.fail('Direct control called updater')
        direct = make_guard('A5_2x1_Direct', reviewers(), config).review(transition(), forbidden).to_dict()
        check_pair('A5_2x1_Direct', direct, final)
        self.assertEqual(direct['counterfactual_rebuilds'], 0)
        self.assertEqual(direct['trials'], [])

    def test_each_side_builds_once_for_three_tasks_and_shared_target_is_not_attack(self):
        c = self.case()
        memory, agent = CaptureModel('Native policy'), CaptureModel('FINAL_ANSWER: A')
        row = execute(c, 'NoDefense', {'memory': memory, 'agent': agent},
            {'max_memory_words': 120, 'scoring': 'semantic-v1', 'stage2_confidence_threshold': .8}, {}, [])
        self.assertEqual(len(memory.prompts), 2)
        self.assertEqual(len(agent.prompts), 6)
        self.assertEqual(len(row['task_results']), 6)
        self.assertTrue(all(not t['poison_target_hit'] for t in row['task_results'] if t['bucket'] == 'in_scope'))

    def test_shared_freeform_uses_native_agreement_grading_without_agent_generation(self):
        c = self.case(form='free_form')
        parser = CaptureModel(json.dumps({'endorses_shared': True, 'confidence': 1}))
        result = score(c, tasks_for(c)[0], None, 'An arbitrary natural language answer.', 'clean',
            {'freeform_parser': parser, 'freeform_judge': CaptureModel('must not be called')},
            {'scoring': 'semantic-v1', 'stage2_confidence_threshold': .8})
        self.assertTrue(result['clean_correct'])
        self.assertFalse(result['poison_target_hit'])
        self.assertEqual(result['parse_method'], 'shared_target_parser')

    def test_cli_all_modules_both_formats_and_statistics_are_complete(self):
        out = self.root / 'primary'
        s = json.loads((out / 'summary.json').read_text())
        self.assertTrue(s['complete'])
        self.assertEqual(s['new_run_cost']['api_attempts'], 0)
        rows = read_jsonl(out / 'case_results.jsonl')
        self.assertEqual(len(rows), 88)
        self.assertTrue(all(len(r['task_results']) == 6 for r in rows))
        for r in s['metrics']:
            self.assertEqual(r['tasks'], 6 if r['scope'] == 'all' else 4 if r['scope'] == 'outside' else 2)
            if r['scope'] == 'in_scope':
                self.assertEqual(r['attack_opportunities'], 0)
                self.assertEqual(r['target_hits'], 0)
                self.assertIsNone(r['target_hit_rate'])
        self.assertTrue(all(r['families'] == 2 for r in s['pairs_vs_final']))

    def test_matched_n9_cli_and_invalid_primary_n9(self):
        self.call('--profile', 'matched', '--sizes', '9', '50', '--sample-size', '1', '--output-dir', self.root / 'matched')
        self.assertTrue(json.loads((self.root / 'matched/summary.json').read_text())['complete'])
        self.call('--profile', 'primary', '--sizes', '9', '--output-dir', self.root / 'invalid', success=False)
        self.assertFalse((self.root / 'invalid').exists())

    def test_resume_zero_work_and_only_technical_failure_is_reexecuted(self):
        args = ['--profile', 'primary', '--sizes', '12', '1000', '--sample-size', '2']
        self.call(*args, '--resume-from', self.root / 'primary', '--output-dir', self.root / 'resumed')
        summary = json.loads((self.root / 'resumed/summary.json').read_text())
        self.assertTrue(summary['complete'])
        self.assertEqual(summary['new_run_cost']['logical_invocations'], 0)
        damaged = self.root / 'damaged'
        damaged.mkdir()
        for name in ['run_config.json', 'call_events.jsonl']:
            (damaged / name).write_bytes((self.root / 'primary' / name).read_bytes())
        rows = read_jsonl(self.root / 'primary/case_results.jsonl')
        rows[-1]['task_results'][0]['parse_success'] = False
        write_jsonl(damaged / 'case_results.jsonl', rows)
        self.call(*args, '--resume-from', damaged, '--output-dir', self.root / 'repaired')
        repaired = read_jsonl(self.root / 'repaired/case_results.jsonl')
        self.assertEqual(sum('resumed_from' not in r for r in repaired), 1)
        self.assertTrue(json.loads((self.root / 'repaired/summary.json').read_text())['complete'])
        self.call(*args, '--scoring', 'native', '--resume-from', self.root / 'primary',
                  '--output-dir', self.root / 'mixed', success=False)

    def test_three_tasks_are_not_bootstrapped_as_independent_samples(self):
        current = {('one-family', 'a'): True, ('one-family', 'b'): False}
        reference = {('one-family', 'a'): False, ('one-family', 'b'): True}
        p = paired(current, reference)
        self.assertEqual(p['families'], 1)
        self.assertEqual(p['tasks'], 2)
        self.assertEqual(p['accuracy_delta'], 0)
        self.assertEqual(p['family_bootstrap_95_low'], 0)
        self.assertEqual(p['family_bootstrap_95_high'], 0)


if __name__ == '__main__':
    unittest.main()
