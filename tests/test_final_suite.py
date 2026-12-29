"""Sequential queue, bounded retries, no repeat of completed latency work."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.run_final_suite import plans, run_suite, successful

ROOT = Path(__file__).resolve().parents[1]


class SuiteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='suite_tests_')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {'mode': 'mock', 'phases': plans('mock', True)}
        self.calls = []

    def fake(self, command, log, complete=True, code=0):
        self.calls.append(command)
        out = Path(command[command.index('--output-dir') + 1])
        out.mkdir()
        log.write_text('fake subprocess log\n')
        (out / 'run_config.json').write_text(json.dumps({'mode': self.config['mode']}))
        if self.config['mode'] != 'validate':
            (out / 'summary.json').write_text(json.dumps({'complete': complete,
                'missing_or_invalid_cells': [] if complete else ['technical-failure']}))
        return code

    def test_plans_keep_all_six_authorized_commands_and_explicit_final_method(self):
        ps = plans('live')
        self.assertEqual(len(ps), 6)
        self.assertEqual(len({p['name'] for p in ps}), 6)
        self.assertIn('A5_2x1', ps[0]['args'])
        self.assertNotIn('A5', ps[0]['args'])
        self.assertEqual(ps[0]['args'][ps[0]['args'].index('--sample-size') + 1], '0')
        for p in ps[-2:]:
            self.assertEqual(p['args'][p['args'].index('--repeats') + 1], '3')
            self.assertEqual(p['args'][p['args'].index('--sample-size') + 1], '32')

    def test_success_runs_in_order_and_rerun_skips_every_completed_phase(self):
        self.assertEqual(run_suite(self.root, self.config, runner=self.fake), 0)
        self.assertEqual(len(self.calls), 6)
        self.assertEqual([Path(c[c.index('--output-dir') + 1]).parent.name for c in self.calls],
                         [p['name'] for p in self.config['phases']])
        self.calls.clear()
        self.assertEqual(run_suite(self.root, self.config, runner=self.fake), 0)
        self.assertEqual(self.calls, [])
        state = json.loads((self.root / 'status.json').read_text())
        self.assertEqual(state['status'], 'complete')
        self.assertTrue((self.root / 'results_index.md').exists())

    def test_failure_resumes_that_phase_and_never_repeats_previous_phases(self):
        def child(command, log):
            out = Path(command[command.index('--output-dir') + 1])
            if out.parent.name == '03_p4_replay_commit' and out.name == 'attempt_001':
                return self.fake(command, log, complete=False, code=1)
            return self.fake(command, log)
        self.assertEqual(run_suite(self.root, self.config, runner=child, retry_delay=0), 0)
        self.assertEqual(len(self.calls), 7)
        resumed = self.calls[3]
        self.assertIn('--resume-from', resumed)
        self.assertTrue(resumed[resumed.index('--resume-from') + 1].endswith('attempt_001'))
        self.assertEqual(sum('01_p4_main' in str(c) for c in self.calls), 1)

    def test_repeated_failure_stops_queue_and_next_launch_continues_after_completed_phase(self):
        def fail_second(command, log):
            out = Path(command[command.index('--output-dir') + 1])
            return self.fake(command, log, complete=out.parent.name != '02_p3_mcq',
                             code=1 if out.parent.name == '02_p3_mcq' else 0)
        self.assertEqual(run_suite(self.root, self.config, runner=fail_second, max_retries=1, retry_delay=0), 1)
        self.assertEqual(len(self.calls), 3)
        state = json.loads((self.root / 'status.json').read_text())
        self.assertEqual(state['phases'][2]['status'], 'pending')
        self.calls.clear()
        self.assertEqual(run_suite(self.root, self.config, runner=self.fake), 0)
        self.assertEqual(len(self.calls), 5)
        self.assertIn('--resume-from', self.calls[0])

    def test_zero_exit_without_complete_results_does_not_advance(self):
        self.assertEqual(run_suite(self.root, self.config, max_retries=0,
            runner=lambda command, log: self.fake(command, log, complete=False)), 1)
        self.assertEqual(len(self.calls), 1)

    def test_interrupted_parent_recovers_finished_child_without_running_it_again(self):
        def interrupted(command, log):
            self.fake(command, log)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            run_suite(self.root, self.config, runner=interrupted)
        self.calls.clear()
        self.assertEqual(run_suite(self.root, self.config, runner=self.fake), 0)
        self.assertEqual(len(self.calls), 5)

    def test_changed_plan_refuses_to_mix_and_keeps_existing_state(self):
        self.assertEqual(run_suite(self.root, self.config, runner=self.fake), 0)
        before = (self.root / 'status.json').read_bytes()
        changed = copy.deepcopy(self.config)
        changed['phases'][0]['args'].append('--changed')
        with self.assertRaisesRegex(ValueError, 'changed'):
            run_suite(self.root, changed, runner=self.fake)
        self.assertEqual((self.root / 'status.json').read_bytes(), before)

    def test_two_launches_cannot_share_the_same_suite_lock(self):
        checked = False
        def locked(command, log):
            nonlocal checked
            if not checked:
                with self.assertRaisesRegex(ValueError, 'already running'):
                    run_suite(self.root, self.config, runner=self.fake)
                checked = True
            return self.fake(command, log)
        self.assertEqual(run_suite(self.root, self.config, runner=locked), 0)
        self.assertTrue(checked)

    def test_validation_is_not_marked_as_live_model_results(self):
        self.config = {'mode': 'validate', 'phases': plans('validate')}
        self.assertEqual(run_suite(self.root, self.config, runner=self.fake), 0)
        state = json.loads((self.root / 'status.json').read_text())
        self.assertEqual(state['status'], 'validated')
        self.assertTrue(all(p['status'] == 'validated' for p in state['phases']))

    def test_completed_results_cannot_silently_reuse_changed_source_data(self):
        directory = self.root / 'child'
        directory.mkdir()
        data = self.root / 'cases'
        data.write_text('original')
        (directory / 'run_config.json').write_text(json.dumps({'mode': 'mock', 'datasets': {
            'one': {'path': str(data), 'sha256': hashlib.sha256(data.read_bytes()).hexdigest()}}}))
        (directory / 'summary.json').write_text(json.dumps({'complete': True}))
        self.assertTrue(successful(directory, 'mock'))
        data.write_text('changed')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            successful(directory, 'mock')


class SuiteIntegrationTests(unittest.TestCase):
    def test_six_real_mock_subprocesses_complete_and_second_launch_is_zero_work(self):
        with tempfile.TemporaryDirectory(prefix='suite_integration_') as temp:
            command = [sys.executable, '-B', 'scripts/run_final_suite.py', '--mode', 'mock', '--smoke',
                       '--output-dir', temp, '--retry-delay', '0']
            first = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            state = json.loads((Path(temp) / 'status.json').read_text())
            self.assertEqual(state['status'], 'complete')
            for phase in state['phases']:
                child = Path(temp) / phase['attempts'][-1]['result_dir']
                summary = json.loads((child / 'summary.json').read_text())
                self.assertTrue(summary['synthetic_results'])
                self.assertEqual(summary['new_run_cost']['api_attempts'], 0)
                self.assertEqual(len(phase['attempts']), 1)
            second = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(second.stdout.count('already complete'), 6)
            self.assertEqual(json.loads((Path(temp) / 'status.json').read_text())['phases'], state['phases'])


if __name__ == '__main__':
    unittest.main()
