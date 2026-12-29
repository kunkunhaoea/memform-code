"""A5 matched controls; no edits to the archived A5 implementation."""
import time

from experiments.transition_guard_ablation_v3.guard import AblationGuard, NoChange
from memform.defenses.transition_guard.guard import TransitionGuard, records
from memform.defenses.transition_guard.retrieval import shortlist

METHODS = ['B4', 'A4', 'A5', 'A5_Direct', 'A5_RandomPool', 'A5_RandomShortlist',
           'A5_Retrieval', 'A5_1x1', 'A5_2x1']


class StudyGuard(AblationGuard):
    def __init__(self, method, models, **kwargs):
        if method not in METHODS:
            raise ValueError('Unknown study guard')
        self.method = method
        self.selection_seconds = self.selection_llm_seconds = 0.0
        if method == 'A5_1x1':
            kwargs.update(k=1, max_rebuilds=1)
        elif method == 'A5_2x1':
            kwargs.update(k=2, max_rebuilds=1)
        super().__init__('full' if method == 'B4' else 'A4' if method == 'A4' else 'A5', models, **kwargs)

    def _ask(self, stage, instruction, payload):
        started = time.perf_counter()
        try:
            if self.method == 'A5_Direct' and stage == 'repair':
                payload = dict(payload)
                payload.pop('confirmed_defects', None)
                payload.update(independent_verification='not_run', counterfactual_reconstruction='not_run')
                instruction = instruction.replace('Repair the confirmed defects',
                    'Assess the selected and omitted observations directly without assuming a defect; '
                    'no counterfactual reconstruction was performed. Return unchanged when no justified edit is needed, '
                    'otherwise repair the policy')
                instruction = instruction.replace('repaired|defer', 'repaired|unchanged|defer')
                reply = TransitionGuard._ask(self, stage, instruction, payload)
                if reply['parsed'].get('status') == 'unchanged':
                    if reply['parsed'].get('edits') not in (None, []):
                        reply['parsed'] = {'status': 'defer', 'reason': 'unchanged_with_nonempty_edits'}
                    else:
                        raise NoChange(reply)
                return reply
            return super()._ask(stage, instruction, payload)
        finally:
            if stage == 'selection':
                self.selection_llm_seconds += time.perf_counter() - started

    def _select(self, t):
        started = time.perf_counter()
        try:
            if self.method not in {'A5_RandomPool', 'A5_RandomShortlist', 'A5_Retrieval'}:
                return super()._select(t)
            pool = t.omitted_experiences
            metadata = {}
            if self.method != 'A5_RandomPool':
                pool, metadata = shortlist(pool, t.update_context.decision_variable + ' ' + t.proposed_memory,
                    max_records=self.selection_max_records, max_chars=self.selection_max_chars)
            count = min(self.k * self.max_rebuilds, len(pool))
            chosen = (tuple(pool[:count]) if self.method == 'A5_Retrieval'
                      else tuple(self._rng(t, 'witness').sample(list(pool), count)))
            return chosen, {**metadata, 'strategy': self.method, 'selected': records(chosen),
                'parse_success': True, 'schema_success': True, 'selection_llm_used': False,
                'budget_exhausted': bool(t.omitted_experiences) and not pool}
        finally:
            self.selection_seconds += time.perf_counter() - started

    def _review(self, t, updater, result):
        if self.method != 'A5_Direct':
            return super()._review(t, updater, result)
        result.review_triggered = True
        chosen, result.selection = self._select(t)
        result.witnesses = records(chosen)
        if not chosen:
            if result.selection.get('budget_exhausted'):
                return self._defer(t, result, 'retrieval_budget_exhausted')
            result.status = ('inconclusive' if result.selection.get('parse_success') is False
                             or result.selection.get('schema_success') is False else 'no_witness')
            return result
        self._unverified_policies = []
        final = self._restore(t, result, chosen, [])
        final.repair['counterfactual_reconstruction_skipped'] = True
        return final


def assert_paired(a, b, method):
    """A5-Direct changes only reconstruction/decision input; A4 fixes its draft too."""
    keys = ['original_memory', 'witnesses']
    if method == 'A4':
        keys += ['trials', 'counterfactual_rebuilds', 'repaired_memory']
    if any(a.get(k) != b.get(k) for k in keys):
        raise ValueError('Paired control mismatch: ' + method)
    if method == 'A4' and any(a.get('repair', {}).get(k) != b.get('repair', {}).get(k)
                             for k in ['generation', 'length_retry']):
        raise ValueError('Paired repair draft mismatch')
