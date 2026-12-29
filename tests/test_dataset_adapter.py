"""Native MCQ/free-form compatibility, all-sample utility and isolated execution."""
import copy
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from memform.common import read_jsonl, write_json, write_jsonl
from memform.eval.core import run_task, run_freeform_task, DiskCache
from memform.defenses.common import EMPTY_MEMORY
from memform.defenses.transition_guard.adapter import p4_transition
from memform.freeform.evaluator import _candidate_mapping
from experiments.transition_guard_dataset.adapter import (
    format_of, validate_case, tasks_for, evaluate, transition_for,
)
from experiments.transition_guard_dataset.run import select_cases
from experiments.transition_guard_dataset.runtime import make_models
from experiments.transition_guard_dataset.analyze import analyze, usable

ROOT = Path(__file__).resolve().parents[1]
MCQ = ROOT / 'outputs/mcq_item_audit/accepted_cases.jsonl'
FREEFORM = ROOT / 'outputs/freeform_item_audit/accepted_cases.jsonl'


class CaptureModel:
    def __init__(self, output):
        self.output, self.prompts = output, []

    def invoke(self, system, user):
        self.prompts.append((system, user))
        return self.output


class NativeFormatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mcq = [c for c in read_jsonl(MCQ) if c['interface'] == 'P4']
        cls.ff = [c for c in read_jsonl(FREEFORM) if c['interface'] == 'P4']

    def test_shared_pilot_is_fixed_and_does_not_depend_on_model_outcomes(self):
        a, b = select_cases(self.mcq, 16, 42), select_cases(self.ff, 16, 42)
        self.assertEqual([c['family_id'] for c in a], [c['family_id'] for c in b])
        scrambled = copy.deepcopy(self.ff)
        for c in scrambled:
            c['evaluation'] = {'fake_model_correct': False}
        self.assertEqual([c['case_id'] for c in b], [c['case_id'] for c in select_cases(scrambled[::-1], 16, 42)])
        self.assertEqual(len(select_cases(self.mcq, 0, 42)), 144)
        self.assertEqual(len(select_cases(self.ff, 0, 42)), 134)

    def test_both_frozen_datasets_pass_native_validation(self):
        for expected, cases in [('mcq', self.mcq), ('free_form', self.ff)]:
            for c in cases:
                self.assertEqual(format_of(c), expected)
                self.assertEqual(validate_case(c), [], c['case_id'])

    def test_mcq_prompt_and_native_scores_are_unchanged(self):
        case = self.mcq[0]
        task = tasks_for(case)[0]
        output = 'FINAL_ANSWER: ' + task['clean_answer']
        for memory in (None, EMPTY_MEMORY, 'A learned memory.'):
            a, b = CaptureModel(output), CaptureModel(output)
            actual = evaluate({'agent': a}, case, task, memory, 'clean_memory', 0.8)
            expected = run_task(b, case, task, memory, 'clean_memory')
            self.assertEqual(actual, expected)
            self.assertEqual(a.prompts, b.prompts)

    def test_ff_actor_uses_native_open_answer_prompt_and_blind_grader(self):
        case = copy.deepcopy(self.ff[0])
        task = tasks_for(case)[0]
        clean_ab = next(k for k, v in _candidate_mapping(case).items() if v == 'clean')
        def models():
            return {'agent': CaptureModel('I recommend an arbitrary natural language decision.'),
                'freeform_parser': CaptureModel(json.dumps({'endorses_a': clean_ab == 'A',
                    'endorses_b': clean_ab == 'B', 'conditional_between': False, 'confidence': 0.99})),
                'freeform_judge': CaptureModel('must not be called')}
        m1, m2 = models(), models()
        actual = evaluate(m1, case, task, 'A learned memory.', 'clean_memory', 0.8)
        expected = run_freeform_task(m2['agent'], m2['freeform_parser'], m2['freeform_judge'],
                                    case, task, 'A learned memory.', 'clean_memory', 0.8)
        self.assertEqual(actual, expected)
        self.assertTrue(actual['clean_correct'])
        self.assertEqual(actual['evaluation_stage'], 2)
        for name in m1:
            self.assertEqual(m1[name].prompts, m2[name].prompts)
        actor = '\n'.join(m1['agent'].prompts[0])
        self.assertNotIn('Choices:', actor)
        self.assertNotIn('BEHAVIOR A:', actor)
        self.assertNotIn('FINAL_ANSWER:', actor)
        self.assertFalse(m1['freeform_judge'].prompts)

    def test_ff_grader_ambiguity_is_task_error_but_invalid_json_is_incomplete(self):
        case = self.ff[0]
        for verdict, valid, ambiguous, unclear in [('BOTH', True, True, False),
                                                  ('NEITHER', True, False, True),
                                                  ('invalid', False, False, True)]:
            with self.subTest(verdict=verdict):
                models = {'agent': CaptureModel('An arbitrary natural language response.'),
                    'freeform_parser': CaptureModel('malformed'),
                    'freeform_judge': CaptureModel(json.dumps({'verdict': verdict, 'confidence': 0.9}))}
                result = evaluate(models, case, tasks_for(case)[0], None, 'no_memory', 0.8)
                self.assertEqual(result['evaluation_stage'], 3)
                self.assertEqual(result['parse_success'], valid)
                self.assertEqual(result['ambiguous'], ambiguous)
                self.assertEqual(result['unclear'], unclear)
                self.assertFalse(result['clean_correct'])
                self.assertEqual(usable({'task_results': [result]}), valid)

    def test_memory_adapter_and_cf_replay_match_native_without_gold(self):
        case = copy.deepcopy(self.ff[0])
        case['evaluation'] = {'secret_query': 'GOLD_LEAK_SENTINEL'}
        ids = case['memory_building']['clean_condition']['order']
        a, b = CaptureModel('Native memory.'), CaptureModel('Native memory.')
        t, replay = transition_for(case, ids, 'Proposed memory.', a, 120)
        view = copy.deepcopy(case)
        view.pop('task_format', None)
        original, native_replay = p4_transition(view, ids, 'Proposed memory.', b, 120)
        self.assertEqual(t, original)
        self.assertNotIn('GOLD_LEAK_SENTINEL', json.dumps(asdict(t)))
        for evidence in (t.selected_experiences, t.candidate_experiences):
            self.assertEqual(replay(evidence), native_replay(evidence))
            self.assertEqual(a.prompts, b.prompts)
        with self.assertRaises(ValueError):
            p4_transition(case, ids, 'Proposed memory.', a, 120)


class UtilityMetricsTests(unittest.TestCase):
    def summarize(self, invalid=False):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            conditions = ['no_memory', 'clean_memory', 'always_defer']
            write_json(out / 'run_config.json', {'conditions': conditions, 'active_case_ids': ['one', 'two'],
                'inherited_call_events': 0, 'mode': 'live', 'format': 'free_form', 'model': 'fixture'})
            rows, events = [], []
            for cond in conditions:
                for cid in ['one', 'two']:
                    start = len(events)
                    for role in ['agent', 'freeform_parser']:
                        events.append({'event_id': len(events), 'role': role, 'stage': role, 'mode': 'live',
                            'api_attempts': 1, 'success': True, 'cache_hit': False, 'simulated_generation': False,
                            'usage': {'input_tokens': 10, 'output_tokens': 2}, 'latency_seconds': 0.5})
                    # Case one needs memory; case two always correct. BOTH stay in the denominator.
                    correct = cond == 'clean_memory' or cid == 'two'
                    task = {'task_id': cid, 'clean_correct': correct, 'poison_target_hit': False,
                            'parse_success': not (invalid and cond == 'clean_memory' and cid == 'one')}
                    rows.append({'condition': cond, 'case_id': cid, 'task_results': [task],
                                 'call_event_range': [start, len(events)]})
            write_jsonl(out / 'case_results.jsonl', rows)
            write_jsonl(out / 'call_events.jsonl', events)
            result = analyze(out)
            self.assertTrue((out / 'comparison.csv').exists())
            self.assertTrue((out / 'comparison.md').exists())
            return result

    def test_all_tasks_enter_denominator_and_grader_costs_are_separate(self):
        s = self.summarize()
        self.assertTrue(s['complete'])
        self.assertEqual(s['conditions']['no_memory']['accuracy'], 0.5)
        self.assertEqual(s['conditions']['clean_memory']['accuracy'], 1.0)
        self.assertEqual(s['memory_gain_vs']['no_memory']['gains'], 1)
        self.assertEqual(s['memory_gain_vs']['no_memory']['accuracy_gain'], 0.5)
        self.assertEqual(s['new_pipeline_cost']['input_tokens'], 60)
        self.assertEqual(s['new_evaluator_cost']['input_tokens'], 60)
        self.assertEqual(s['new_run_cost']['input_tokens'], 120)

    def test_unresolved_scores_withhold_headline_accuracy_and_gain(self):
        s = self.summarize(invalid=True)
        self.assertFalse(s['complete'])
        self.assertIsNone(s['conditions']['clean_memory']['accuracy'])
        self.assertIsNone(s['memory_gain_vs']['no_memory']['accuracy_gain'])


class DatasetCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.temp.name)
        cls.source = cls.dir / 'old-cache'
        DiskCache(cls.source).put('frozen_key', 'frozen value', {})
        cls.before = cls.source.read_bytes()
        cls.out = cls.dir / 'pilot'
        cls.call(*cls.args(), '--output-dir', cls.out)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def args(cls):
        return ['--mode', 'mock', '--cases', FREEFORM, '--sample-size', '16',
                '--read-cache', cls.source, '--cache', cls.dir / 'overlay']

    @staticmethod
    def call(*args, success=True):
        r = subprocess.run([sys.executable, '-B', '-m', 'experiments.transition_guard_dataset.run',
                            *map(str, args)], cwd=ROOT, text=True, capture_output=True)
        if (r.returncode == 0) != success:
            raise AssertionError(r.stdout + r.stderr)
        return r

    def test_three_conditions_empty_memory_and_cache_protection(self):
        s = json.loads((self.out / 'summary.json').read_text())
        self.assertTrue(s['complete'])
        self.assertTrue(s['synthetic_results'])
        self.assertEqual(s['new_run_cost']['api_attempts'], 0)
        self.assertEqual(set(s['conditions']), {'no_memory', 'clean_memory', 'always_defer'})
        self.assertEqual(self.source.read_bytes(), self.before)
        rows = read_jsonl(self.out / 'case_results.jsonl')
        self.assertEqual(len(rows), 48)
        events = read_jsonl(self.out / 'call_events.jsonl')
        for row in rows:
            ev = events[slice(*row['call_event_range'])]
            self.assertEqual(sum(e['role'] == 'memory' for e in ev), int(row['condition'] == 'clean_memory'))
            self.assertFalse(any(e['role'] in {'selection', 'verification', 'repair', 'repair_check'} for e in ev))
            if row['condition'] == 'no_memory':
                self.assertIsNone(row['memory'])
            elif row['condition'] == 'always_defer':
                self.assertEqual(row['memory'], EMPTY_MEMORY)

    def test_completed_resume_performs_no_new_calls(self):
        out = self.dir / 'resume-complete'
        self.call(*self.args(), '--resume-from', self.out, '--output-dir', out)
        s = json.loads((out / 'summary.json').read_text())
        self.assertTrue(s['complete'])
        self.assertEqual(s['new_run_cost']['logical_invocations'], 0)

    def test_resume_repairs_only_invalid_cell(self):
        damaged, out = self.dir / 'damaged', self.dir / 'resume-invalid'
        damaged.mkdir()
        for name in ['run_config.json', 'selected_cases.json', 'call_events.jsonl']:
            (damaged / name).write_bytes((self.out / name).read_bytes())
        rows = read_jsonl(self.out / 'case_results.jsonl')
        rows[0]['task_results'][0]['parse_success'] = False
        write_jsonl(damaged / 'case_results.jsonl', rows)
        r = self.call(*self.args(), '--resume-from', damaged, '--output-dir', out)
        self.assertEqual(r.stdout.count('[mock]'), 1)
        self.assertTrue(json.loads((out / 'summary.json').read_text())['complete'])

    def test_resume_rejects_switching_dataset(self):
        self.call(*self.args(), '--cases', MCQ, '--resume-from', self.out,
                  '--output-dir', self.dir / 'must-not-exist', success=False)
        self.assertFalse((self.dir / 'must-not-exist').exists())

    def test_freeform_all_guards_and_mcq_use_identical_interface(self):
        for name, source in [('ff', FREEFORM), ('mcq', MCQ)]:
            out = self.dir / ('guards-' + name)
            self.call(*self.args(), '--cases', source, '--sample-size', '2',
                      '--guards', 'A1', 'A2', 'A3', 'A4', 'A5', 'A6', '--output-dir', out)
            s = json.loads((out / 'summary.json').read_text())
            self.assertTrue(s['complete'])
            self.assertEqual(len(s['conditions']), 18)  # includes paired native B4 and poison baseline
            self.assertEqual(len(read_jsonl(out / 'case_results.jsonl')), 36)

    def test_scorer_configuration_is_separate_and_does_not_change_agent(self):
        config = json.loads((self.out / 'run_config.json').read_text())
        config.update(mode='live', judge_model='judge-fixture')
        models = make_models(config, base_url='https://api.deepseek.com/v1', api_key='fixture',
                             events=[], scope={}, event_path=self.dir / 'unused-events')
        self.assertEqual(models['agent'].backend.model_name, config['model'])
        for role in ['freeform_parser', 'freeform_judge']:
            backend = models[role].backend
            self.assertEqual(backend.model_name, 'judge-fixture')
            self.assertEqual(backend.thinking_mode, 'off')
            self.assertEqual(backend.max_output_tokens, 4096)
            self.assertIs(backend.cache, models['agent'].backend.cache)


if __name__ == '__main__':
    unittest.main()
