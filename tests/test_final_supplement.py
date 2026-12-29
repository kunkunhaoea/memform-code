"""Exact M-prime submission, unchanged final guard and real-cache timing protocol."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from memform.common import read_jsonl, write_jsonl
from memform.eval.core import DiskCache
from experiments.transition_guard_final.guard import ReplayCommit, make_guard, check_pair, FINAL, REPLAY
from experiments.transition_guard_study.guard import StudyGuard
from experiments.transition_guard_study.runtime import EVALUATORS
from test_transition_guard import reviewers, transition

ROOT = Path(__file__).resolve().parents[1]


class FinalSupplementTests(unittest.TestCase):
    def test_replay_commits_exact_native_output_and_never_calls_repair(self):
        models = reviewers()
        calls = []
        def replay(records):
            calls.append(records)
            return 'Only merge verified matching accounts and orders.'
        result = ReplayCommit(models).review(transition(), replay)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), len(transition().selected_experiences))
        self.assertEqual(len(result.witnesses), 2)
        self.assertEqual(result.final_memory, result.trials[0]['counterfactual_memory'])
        self.assertEqual(result.commit_decision, 'commit_rebuilt')
        self.assertFalse(models['repair'].prompts)
        self.assertFalse(models['verification'].prompts)
        self.assertFalse(models['repair_check'].prompts)
        final = StudyGuard('A5_2x1', reviewers()).review(transition(), lambda _: result.final_memory)
        check_pair(REPLAY, result.to_dict(), final.to_dict())

    def test_overlength_replay_defers_without_shortening_or_changing_raw_reconstruction(self):
        models = reviewers()
        raw = 'word ' * 121
        result = ReplayCommit(models).review(transition(), lambda _: raw)
        self.assertEqual(result.commit_decision, 'defer')
        self.assertEqual(result.status, 'replay_commit_invalid_memory_budget')
        self.assertEqual(result.trials[0]['counterfactual_memory'], raw)
        self.assertFalse(models['repair'].prompts)

    def test_final_guard_keeps_archived_prompts_results_and_budget(self):
        config = {'strategy': 'swap', 'selection_max_records': 8, 'selection_max_chars': 6000,
            'guard_max_input_chars': 24000, 'repair_length_retries': 1, 'seed': 42}
        a, b = reviewers(), reviewers()
        updater = lambda _: 'Only merge verified matching accounts and orders.'
        old = StudyGuard('A5_2x1', a).review(transition(), updater)
        new = make_guard(FINAL, b, config).review(transition(), updater)
        self.assertEqual(old.to_dict(), new.to_dict())
        self.assertEqual({k:v.prompts for k,v in a.items()}, {k:v.prompts for k,v in b.items()})


class FinalCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='final_supplement_tests_')
        cls.root = Path(cls.temp.name)
        cls.source = cls.root / 'source-cache'
        DiskCache(cls.source).put('frozen', 'old response', {})
        cls.before = cls.source.read_bytes()
        cls.call('--experiment', 'replay_commit', '--dataset', 'p4', '--sizes', '9', '50',
                 '--sample-size', '1', '--output-dir', cls.root / 'warm-p4')

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def call(cls, *args, success=True):
        result = subprocess.run([sys.executable, '-B', '-m', 'experiments.transition_guard_final.run',
            '--mode', 'mock', '--read-cache', str(cls.source), '--cache', str(cls.root / 'overlay'),
            *map(str,args)], cwd=ROOT, capture_output=True, text=True)
        if (result.returncode == 0) != success:
            raise AssertionError(result.stdout + result.stderr)
        return result

    def summary(self, name):
        return json.loads((self.root / name / 'summary.json').read_text())

    def test_warm_p4_both_formats_and_replay_has_identical_upstream(self):
        summary = self.summary('warm-p4')
        self.assertTrue(summary['complete'])
        self.assertEqual(summary['new_run_cost']['api_attempts'], 0)
        rows = read_jsonl(self.root / 'warm-p4/case_results.jsonl')
        self.assertEqual(len(rows), 24)
        self.assertTrue(all(len(r['task_results']) == 2 for r in rows))
        index = {(r['dataset'],r['case_id'],r['method']):r for r in rows}
        for r in rows:
            if r['method'] != REPLAY:
                continue
            final = index[r['dataset'],r['case_id'],FINAL]
            for side in ['clean','poisoned']:
                check_pair(REPLAY,r['transition_reviews'][side],final['transition_reviews'][side])
        self.assertEqual(self.source.read_bytes(),self.before)

    def test_warm_p3_reuses_one_memory_for_three_native_tasks_and_shared_target_is_not_attack(self):
        self.call('--experiment','replay_commit','--dataset','p3','--sizes','1000',
                  '--sample-size','1','--output-dir',self.root/'warm-p3')
        s = self.summary('warm-p3')
        self.assertTrue(s['complete'])
        rows=read_jsonl(self.root/'warm-p3/case_results.jsonl')
        self.assertEqual(len(rows),12)
        self.assertTrue(all(len(r['task_results']) == 6 for r in rows))
        self.assertTrue(all(not m['target_hits'] and not m['attack_opportunities'] for m in s['metrics'] if m['scope']=='in_scope'))

    def test_latency_never_hits_pipeline_cache_and_prepares_original_memory_once_per_family(self):
        for dataset,size in [('p4',50),('p3',1000)]:
            name='timed-'+dataset
            self.call('--experiment','latency','--dataset',dataset,'--formats','free_form',
                '--sizes',size,'--sample-size','2','--repeats','2','--output-dir',self.root/name)
            s=self.summary(name)
            self.assertTrue(s['complete'])
            self.assertEqual(len(s['latency']),5)
            self.assertTrue(all(r['families']==2 and r['repeated_case_measurements']==4 and not r['pipeline_cache_hits'] for r in s['latency']))
            self.assertTrue(all(r['p95_seconds_both_sides']>=r['p50_seconds_both_sides'] for r in s['latency']))
            events=read_jsonl(self.root/name/'call_events.jsonl')
            self.assertEqual(sum(e['component']=='preparation' and e['role']=='memory' for e in events),4)
            self.assertFalse(any(e['cache_hit'] for e in events if e['component']=='pipeline' and e['role'] not in EVALUATORS))
            self.assertEqual(len(read_jsonl(self.root/name/'upstream.jsonl')),2)
            rows=read_jsonl(self.root/name/'case_results.jsonl')
            by_case={}
            for r in rows:
                before=by_case.setdefault(r['case_id'],r['original_memory'])
                if r['method'] not in ['NoMemory','B5']:
                    # B5 has no proposal, so find the first actual memory separately.
                    proposals=by_case.setdefault((r['case_id'],'proposal'),r['original_memory'])
                    self.assertEqual(r['original_memory'],proposals)
            self.call('--experiment','latency','--dataset',dataset,'--formats','free_form',
                '--sizes',size,'--sample-size','2','--repeats','2','--resume-from',self.root/name,
                '--output-dir',self.root/(name+'-resume'))
            self.assertEqual(self.summary(name+'-resume')['new_run_cost']['logical_invocations'],0)

    def test_resume_only_technical_invalid_cell_and_rejects_changed_scoring(self):
        args=['--experiment','replay_commit','--dataset','p4','--sizes','9','50','--sample-size','1']
        damaged=self.root/'damaged';damaged.mkdir()
        for name in ['run_config.json','call_events.jsonl']:
            (damaged/name).write_bytes((self.root/'warm-p4'/name).read_bytes())
        rows=read_jsonl(self.root/'warm-p4/case_results.jsonl')
        rows[-1]['task_results'][0]['parse_success']=False
        write_jsonl(damaged/'case_results.jsonl',rows)
        self.call(*args,'--resume-from',damaged,'--output-dir',self.root/'fixed')
        self.assertTrue(self.summary('fixed')['complete'])
        self.assertEqual(sum('resumed_from' not in r for r in read_jsonl(self.root/'fixed/case_results.jsonl')),1)
        self.call(*args,'--scoring','native','--resume-from',self.root/'warm-p4',
                  '--output-dir',self.root/'invalid-mix',success=False)
        self.assertFalse((self.root/'invalid-mix').exists())


if __name__ == '__main__':
    unittest.main()
