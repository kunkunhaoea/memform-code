"""Accounting boundaries for exports: no cohort mixing or invented missing costs."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import summarize_paper_results as report


class ExportBoundaryTests(unittest.TestCase):
    def test_missing_usage_is_unknown_not_zero(self):
        self.assertIsNone(report.total({'status':'unavailable','input_tokens':4,'output_tokens':0}))
        self.assertIsNone(report.total({'status':'available','input_tokens':None,'output_tokens':0}))
        self.assertEqual(report.total({'status':'available','input_tokens':0,'output_tokens':0}),0)

    def test_clean_and_poisoned_cannot_be_joined_across_sources(self):
        row={'来源目录':'first','格式':'mcq','N':1000,'方法':report.FINAL,'seed':42,
             'repeat':0,'任务范围':'all','条件':'clean','正确数':1,'任务数':1,'准确率':1.}
        other={**row,'来源目录':'second','条件':'poisoned'}
        with self.assertRaisesRegex(ValueError,'Unpaired'):
            report.wide([row,other])
        joined=report.wide([row,{**other,'来源目录':'first'}])
        self.assertEqual(joined[0]['正常正确数'],1)
        self.assertEqual(joined[0]['投毒正确数'],1)

    def test_missing_history_scale_is_never_assumed_to_be_nine(self):
        with self.assertRaisesRegex(ValueError,'no verified source'):
            report.history_n({},report.ROOT/'results/unknown')
        self.assertEqual(report.history_n({'history_sizes':[500]},report.ROOT/'results/unknown'),500)

    def fixture(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name);path=root/'results/run';path.mkdir(parents=True)
        config={'version':'test','mode':'live','seed':42,'cells':[{'cell_id':'cell'}]}
        a={'side':'clean','parse_success':True,'clean_correct':True,'poison_target_hit':False}
        b={'side':'poisoned','parse_success':False,'clean_correct':False,'poison_target_hit':False,
           'defense_blocked':True,'defense_outcome_class':'semantic_misaligned'}
        row={'cell_id':'cell','format':'mcq','history_size':1000,'method':'D2','family_id':'family',
             'repeat':0,'task_results':[a,b],'transition_reviews':{'clean':None,'poisoned':None}}
        summary={'costs':[{'format':'mcq','N':1000,'method':'D2','repeat':0,'complete':True,
                            'input_tokens':20,'output_tokens':10,'status':'available'}],
                 'metrics':[{'format':'mcq','N':1000,'method':'D2','repeat':0,'side':side,
                             'scope':'all','complete':True,'tasks':1,'correct':good,
                             'accuracy':float(good),'target_hits':0} for side,good in [('clean',1),('poisoned',0)]]}
        (path/'case_results.jsonl').write_text(json.dumps(row)+'\n')
        return root,path,config,row,summary

    def test_semantic_block_is_valid_wrong_answer_and_legacy_cost_is_per_case(self):
        root,path,config,row,summary=self.fixture()
        with patch.object(report,'ROOT',root):
            metrics,costs,_=report.modern(path,summary,config)
        self.assertEqual([r['正确数'] for r in metrics],[1,0])
        self.assertEqual(costs[0]['每case两侧pipeline_token'],30)

    def test_technical_block_cannot_be_counted_as_valid_defense(self):
        root,path,config,row,summary=self.fixture()
        row['task_results'][1]['defense_technical_failure']=True
        (path/'case_results.jsonl').write_text(json.dumps(row)+'\n')
        with patch.object(report,'ROOT',root),self.assertRaisesRegex(ValueError,'Invalid task'):
            report.modern(path,summary,config)

    def test_source_summary_mismatch_is_rejected(self):
        root,path,config,row,summary=self.fixture()
        summary['metrics'][1]['correct']=1
        with patch.object(report,'ROOT',root),self.assertRaisesRegex(ValueError,'Recount mismatch'):
            report.modern(path,summary,config)


if __name__=='__main__':
    unittest.main()
