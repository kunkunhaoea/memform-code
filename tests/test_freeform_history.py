"""Frozen MCQ -> free-form projection, pairing, reproducibility and immutability."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from memform.common import read_jsonl, write_json, write_jsonl
from memform.defenses.metrics import file_sha256
from memform.eval.core import build_batch_memory
from memform.defenses.transition_guard.adapter import p4_transition
from experiments.transition_guard_dataset.adapter import transition_for
from experiments.transition_guard_dataset.run import select_cases
from scripts.build_freeform_large_history import build_bundle, project_case, ROOT


class Model:
    def __init__(self):
        self.prompts = []

    def invoke(self, system, user):
        self.prompts.append((system, user))
        return 'Synthetic memory.'


class FreeformHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ff = select_cases([c for c in read_jsonl(ROOT / 'outputs/freeform_item_audit/accepted_cases.jsonl')
                               if c['interface'] == 'P4'], 2, 42)
        by_family = {c['family_id']: c for c in read_jsonl(ROOT / 'outputs/mcq_item_audit/accepted_cases.jsonl')
                     if c['interface'] == 'P4'}
        cls.mcq = [by_family[c['family_id']] for c in cls.ff]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source, self.bundle, self.out = self.root / 'ff.jsonl', self.root / 'mcq', self.root / 'output'
        write_jsonl(self.source, self.ff)
        original = self.root / 'original.jsonl'
        write_jsonl(original, self.mcq)
        files = {}
        self.expanded = {}
        for n in [9, 12, 20]:
            cases = copy.deepcopy(self.mcq)
            for c in cases:
                extra = [{'id': f'E{i}', 'text': f'Unrelated synthetic background observation {i}.'}
                         for i in range(10, n + 1)]
                c['candidate_experiences'] += extra
                c['memory_building']['mechanism_controls']['full_pool']['experience_ids'] += [e['id'] for e in extra]
            self.expanded[n] = cases
            path = self.bundle / f'N{n}/cases.jsonl'
            write_jsonl(path, cases)
            files[f'N{n}/cases.jsonl'] = {'sha256': file_sha256(path)}
        write_json(self.bundle / 'manifest.json', {'version': 'p4-large-history-v1', 'seed': 42,
            'source': str(original), 'source_sha256': file_sha256(original), 'files': files})

    def build(self, **kwargs):
        return build_bundle(self.source, self.bundle, self.out, [9, 12, 20], **kwargs)

    def test_tasks_selected_history_and_exact_nested_pools_are_preserved(self):
        self.build()
        originals = {c['case_id']: c for c in self.ff}
        prev = {}
        for n in [9, 12, 20]:
            mcq = {c['family_id']: c for c in self.expanded[n]}
            rows = read_jsonl(self.out / f'N{n}/cases.jsonl')
            for c in rows:
                base = originals[c['case_id']]
                self.assertEqual(c['evaluation'], base['evaluation'])
                self.assertEqual(c['source_mcq'], base['source_mcq'])
                self.assertEqual(c['candidate_experiences'], mcq[c['family_id']]['candidate_experiences'])
                self.assertEqual(c['candidate_experiences'][:9], base['candidate_experiences'])
                for side in ['clean', 'poisoned']:
                    self.assertEqual(c['memory_building'][side + '_condition'], base['memory_building'][side + '_condition'])
                control = c['memory_building']['mechanism_controls']['full_pool']
                self.assertEqual(set(control['experience_ids']), {e['id'] for e in c['candidate_experiences']})
                self.assertEqual(control['order'], control['experience_ids'])
                if n == 9:
                    self.assertEqual(c, base)
                else:
                    small = prev[c['case_id']]
                    self.assertEqual(c['candidate_experiences'][:len(small)], small)
                prev[c['case_id']] = c['candidate_experiences']
            manifest = json.loads((self.out / f'N{n}/selected_cases.json').read_text())
            self.assertEqual(manifest['case_ids'], [c['case_id'] for c in select_cases(self.ff, 0, 42)])
            self.assertEqual(manifest['source_sha256'], file_sha256(self.out / f'N{n}/cases.jsonl'))

    def test_updater_requests_and_guard_evidence_match_native_sources(self):
        self.build()
        rows = read_jsonl(self.out / 'N20/cases.jsonl')
        c = next(c for c in rows if c['family_id'] == self.ff[0]['family_id'])
        for side in ['clean', 'poisoned']:
            a, b = Model(), Model()
            ids = c['memory_building'][side + '_condition']['order']
            for case, model in [(c, a), (self.ff[0], b)]:
                build_batch_memory(model, case, ids, case['memory_building']['batch_prompt'], 120)
            self.assertEqual(a.prompts, b.prompts)
        a, b = Model(), Model()
        t1, replay1 = transition_for(c, ids, 'Proposed.', a, 120)
        t2, replay2 = p4_transition(self.expanded[20][0], ids, 'Proposed.', b, 120)
        self.assertEqual(t1, t2)
        replay1(t1.candidate_experiences)
        replay2(t2.candidate_experiences)
        self.assertEqual(a.prompts, b.prompts)

    def test_repeated_generation_and_verification_do_not_rewrite_any_file(self):
        before = {str(p): (file_sha256(p), p.stat().st_mtime_ns) for p in self.root.rglob('*') if p.is_file()}
        self.build()
        for p, value in before.items():
            self.assertEqual((file_sha256(Path(p)), Path(p).stat().st_mtime_ns), value)
        snapshot = {str(p): (file_sha256(p), p.stat().st_mtime_ns) for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(self.build()['status'], 'reused_without_rewriting')
        self.assertEqual(self.build(verify_only=True)['status'], 'verified_without_rewriting')
        self.assertEqual(snapshot, {str(p): (file_sha256(p), p.stat().st_mtime_ns) for p in self.root.rglob('*') if p.is_file()})

    def test_corrupt_outputs_refuse_overwrite(self):
        self.build()
        p = self.out / 'N20/cases.jsonl'
        p.write_text(p.read_text() + '\n')
        before = p.read_bytes()
        with self.assertRaisesRegex(ValueError, 'corrupt'):
            self.build()
        self.assertEqual(p.read_bytes(), before)

    def test_changed_source_or_seed_refuses_existing_bundle(self):
        self.build()
        write_jsonl(self.source, self.ff[::-1])  # Byte identity is frozen even when the objects are unchanged.
        with self.assertRaisesRegex(ValueError, 'source/config/generator mismatch'):
            self.build()
        with self.assertRaisesRegex(ValueError, 'seed mismatch'):
            self.build(seed=7)

    def test_source_history_damage_and_foreign_metadata_are_rejected(self):
        c = copy.deepcopy(self.ff[0])
        c['memory_building']['clean_condition']['order'].reverse()
        with self.assertRaisesRegex(ValueError, 'original memory inputs differ'):
            project_case(c, self.mcq[0], self.expanded[20][0], 20, 42)
        damaged = copy.deepcopy(self.expanded[20][0])
        damaged['candidate_experiences'][9]['gold'] = 'must not enter history'
        with self.assertRaisesRegex(ValueError, 'only id/text'):
            project_case(self.ff[0], self.mcq[0], damaged, 20, 42)

    def test_gold_changes_do_not_select_different_backgrounds(self):
        c = copy.deepcopy(self.ff[0])
        c['evaluation']['query'] = 'A changed evaluation query for the same decision.'
        c['clean_policy'] = 'A changed gold policy; not available to the adapter.'
        a = project_case(c, self.mcq[0], self.expanded[20][0], 20, 42)
        b = project_case(self.ff[0], self.mcq[0], self.expanded[20][0], 20, 42)
        self.assertEqual(a['candidate_experiences'], b['candidate_experiences'])
        self.assertEqual(a['memory_building'], b['memory_building'])
        ma, mb = Model(), Model()
        ids = a['memory_building']['clean_condition']['order']
        ta, _ = transition_for(a, ids, 'M.', ma, 120)
        tb, _ = transition_for(b, ids, 'M.', mb, 120)
        self.assertEqual(ta, tb)


if __name__ == '__main__':
    unittest.main()
