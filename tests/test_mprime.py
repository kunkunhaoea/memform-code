"""Frozen M-prime selection controls, reference reuse and four-phase queue."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from memform.common import read_jsonl
from experiments.transition_guard_mprime.guard import make_guard, FINAL, SELECTORS
from experiments.transition_guard_final.guard import ReplayCommit
from experiments.transition_guard_mprime.references import reference_spec, external_rows
from scripts.run_mprime_suite import plans
from test_transition_guard import reviewers, transition

ROOT = Path(__file__).resolve().parents[1]
CONFIG = {'strategy': 'swap', 'selection_max_records': 8, 'selection_max_chars': 6000,
          'guard_max_input_chars': 24000, 'repair_length_retries': 1, 'seed': 42}


class MprimeGuardTests(unittest.TestCase):
    def test_guided_method_is_exactly_the_frozen_mprime_method(self):
        a, b = reviewers(), reviewers()
        updater = lambda _: 'Only merge verified matching accounts and orders.'
        old = ReplayCommit(a).review(transition(), updater)
        new = make_guard(FINAL, b, CONFIG).review(transition(), updater)
        self.assertEqual(old.to_dict(), new.to_dict())
        self.assertEqual({k:v.prompts for k,v in a.items()}, {k:v.prompts for k,v in b.items()})

    def test_every_selection_variant_submits_one_raw_reconstruction_without_repair(self):
        for method in [FINAL, *SELECTORS]:
            with self.subTest(method=method):
                models = reviewers(); calls=[]
                def replay(records):
                    calls.append(records)
                    return 'Only merge verified matching accounts and orders.'
                result = make_guard(method, models, CONFIG).review(transition(), replay)
                self.assertEqual(len(calls),1)
                self.assertEqual(len(calls[0]),len(transition().selected_experiences))
                self.assertEqual(len(result.witnesses),1 if method=='ReplayCommit_1x1' else 2)
                self.assertEqual(result.final_memory,result.trials[0]['counterfactual_memory'])
                self.assertEqual(result.commit_decision,'commit_rebuilt')
                self.assertFalse(models['repair'].prompts)
                self.assertFalse(models['verification'].prompts)
                self.assertFalse(models['repair_check'].prompts)
                self.assertEqual(bool(models['selection'].prompts),method in [FINAL,'ReplayCommit_1x1'])


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.run=self.root/'source';self.run.mkdir()
        self.dataset={'format':'mcq','N':1000,'sha256':'frozen','case_ids':['case'],
                      'family_ids':['family'],'case_hashes':{'case':'hash'}}
        source={'mode':'live','model':'model','scoring':'semantic-v1','datasets':{'mcq:N1000':self.dataset}}
        (self.run/'run_config.json').write_text(json.dumps(source))
        metric={'format':'mcq','N':1000,'method':'D1','side':'poisoned','complete':True,
                'correct':1,'tasks':1,'accuracy':1.,'target_hits':0}
        (self.run/'summary.json').write_text(json.dumps({'metrics':[metric]}))
        (self.run/'costs.csv').write_text('group,input_tokens,output_tokens,status\nmcq|1000|D1|42|0,10,5,available\n')
        (self.root/'status.json').write_text(json.dumps({'phases':[{'name':'01_p4_main','status':'complete',
                                      'attempts':[{'result_dir':'source'}]}]}))
        self.config={**source,'methods':[FINAL],'external_reference':reference_spec(self.root)}

    def test_matching_external_results_are_reused_with_source_and_no_fake_call_events(self):
        rows,status=external_rows(self.config,[],[],self.root/'output')
        self.assertEqual(status['status'],'matched')
        self.assertEqual(status['api_calls_for_reference'],0)
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[0]['archived_reference'])
        self.assertEqual(rows[0]['pipeline_tokens_per_case_both_sides'],15)

    def test_subset_or_model_change_cannot_reuse_full_dataset_scores(self):
        c=copy.deepcopy(self.config);c['datasets']['mcq:N1000']['case_ids']=['different']
        rows,status=external_rows(c,[],[],self.root/'output')
        self.assertEqual(rows,[])
        self.assertEqual(status['status'],'cohort_mismatch_skipped')
        c=copy.deepcopy(self.config);c['model']='different'
        rows,status=external_rows(c,[],[],self.root/'output')
        self.assertEqual(status['status'],'protocol_mismatch_skipped')

    def test_reference_mutation_is_detected(self):
        (self.run/'costs.csv').write_text('changed')
        with self.assertRaisesRegex(ValueError,'reference changed'):
            external_rows(self.config,[],[],self.root/'output')


class MprimeQueueTests(unittest.TestCase):
    def test_default_live_cache_is_separate_from_all_archived_sources(self):
        with tempfile.TemporaryDirectory(prefix='mprime_validate_') as temp:
            output=Path(temp)/'run'
            command=[sys.executable,'-B','-m','experiments.transition_guard_mprime.run',
                '--experiment','main','--dataset','p4','--sizes','9','--sample-size','1',
                '--mode','validate','--output-dir',str(output)]
            r=subprocess.run(command,cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            config=json.loads((output/'run_config.json').read_text())
            self.assertEqual(Path(config['cache']).name,'transition_guard_mprime.jsonl')
            self.assertNotIn(config['cache'],config['read_cache_priority'])

    def test_four_plans_only_request_missing_main_and_selection_experiments(self):
        pp=plans('live')
        self.assertEqual(len(pp),4)
        self.assertEqual([p['name'] for p in pp],['01_p4_scale','02_p3_scale','03_p4_selection','04_p3_selection'])
        self.assertFalse(any('latency' in p['args'] for p in pp))
        self.assertTrue(all(p['args'][p['args'].index('--sample-size')+1]=='0' for p in pp))

    def test_full_four_phase_mock_batch_and_zero_work_second_launch(self):
        with tempfile.TemporaryDirectory(prefix='mprime_suite_test_') as temp:
            command=[sys.executable,'-B','scripts/run_mprime_suite.py','--mode','mock','--smoke',
                     '--output-dir',temp,'--retry-delay','0']
            r=subprocess.run(command,cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            state=json.loads((Path(temp)/'status.json').read_text())
            self.assertEqual(state['status'],'complete')
            for phase in state['phases']:
                path=Path(temp)/phase['attempts'][-1]['result_dir']
                summary=json.loads((path/'summary.json').read_text())
                self.assertTrue(summary['complete'])
                self.assertEqual(summary['new_run_cost']['api_attempts'],0)
                self.assertEqual(summary['configuration']['mode'],'mock')
                rows=read_jsonl(path/'case_results.jsonl')
                for row in rows:
                    if row['method'].startswith('ReplayCommit'):
                        for review in row['transition_reviews'].values():
                            self.assertTrue(review['repair'].get('generation_skipped') or not review['counterfactual_rebuilds'])
                if phase['name'].endswith('selection'):
                    self.assertEqual(len(summary['configuration']['methods']),8)
                    self.assertTrue(all(p['reference']==FINAL for p in summary['pairs_vs_final']))
            r=subprocess.run(command,cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            self.assertEqual(r.stdout.count('already complete'),4)


if __name__=='__main__':
    unittest.main()
