"""Experimental variants. The production v6 implementation is never modified."""
from __future__ import annotations

import json
from typing import Any

from memform.defenses.transition_guard.guard import TransitionGuard, GuardContextExceeded, records, valid_citations
from memform.defenses.transition_guard.interface import GuardResult

VERSION = 'transition-guard-ablation-v3-branch-v1'
VARIANTS = {
    'A1': '无反事实重建：直接证据验证→原修复→原审核',
    'A2': '无独立缺口验证：原重建→直接修复→原审核',
    'A3': '无修复分支：原重建→原验证→发现缺口直接回退',
    'A4': '无最终审核：原重建→原验证→原修复→结构合法即提交',
    'A5': '无独立验证及审核：原重建→直接修复→结构合法即提交',
    'A6': '合并请求：选择后一次联合重建、判断、修复，无独立审核',
}


class AuditOmitted(Exception):
    """Stop immediately before the original audit; never fabricate a pass."""


class NoChange(Exception):
    def __init__(self, reply):
        self.reply = reply


class AblationGuard(TransitionGuard):
    def __init__(self, variant, models, *, expected_review=None, **kwargs):
        if variant not in {*VARIANTS, 'full'}:
            raise ValueError('Unknown ablation variant')
        super().__init__('B4', models, **kwargs)
        self.variant, self.expected_review = variant, expected_review

    def _ask(self, stage: str, instruction: str, payload: dict[str, Any]):
        if stage == 'repair_check' and self.variant in {'A4', 'A5'}:
            raise AuditOmitted()
        if stage == 'repair' and self.variant in {'A2', 'A5'}:
            payload = dict(payload)
            payload.pop('confirmed_defects', None)
            payload['independent_verification'] = 'not_run'
            payload['counterfactual_policies'] = self._unverified_policies
            instruction = instruction.replace(
                'Repair the confirmed defects',
                'Assess the observations and counterfactual policies without assuming a defect; '
                'return unchanged when no justified edit is needed, otherwise repair the policy')
            instruction = instruction.replace('repaired|defer', 'repaired|unchanged|defer')
        reply = super()._ask(stage, instruction, payload)
        if stage == 'repair' and self.variant in {'A2', 'A5'} and reply['parsed'].get('status') == 'unchanged':
            if reply['parsed'].get('edits') not in (None, []):
                reply['parsed'] = {'status': 'defer', 'reason': 'unchanged_with_nonempty_edits'}
            else:
                raise NoChange(reply)
        return reply

    def _restore(self, t, result, witness, findings):
        if self.variant == 'A3':
            result.evidence_gap = True
            result.repair = {'generation_skipped': True, 'audit_skipped': True,
                             'reason': 'No repair candidate exists; defer on a confirmed gap.'}
            return self._defer(t, result, 'gap_defer_without_repair')
        try:
            final = super()._restore(t, result, witness, findings)
        except AuditOmitted:
            # Reached only AFTER v6 edit/citation/span/word-count validation.
            if not result.repaired_memory:
                raise RuntimeError('Missing structurally valid repair at audit boundary')
            result.repair['validation'] = {'audit_skipped': True, 'effective_verdict': 'not_run',
                                          'structural_validation': 'passed'}
            result.final_memory = result.repaired_memory
            result.commit_decision, result.status = 'commit_repaired', 'repaired_without_audit'
            final = result
        except NoChange as exc:
            result.repair = {'generation': exc.reply, 'audit_skipped': True,
                             'reason': 'No modification proposed.'}
            result.final_memory, result.commit_decision = t.proposed_memory, 'commit_original'
            result.status = 'unchanged_without_verifier'
            final = result
        if self.variant in {'A2', 'A5'}:
            # Absence of a verifier is not a confirmed evidence gap.
            final.evidence_gap = False
            final.repair['independent_verification_skipped'] = True
        return final

    def review(self, t, updater):
        result = super().review(t, updater)
        if self.expected_review is not None and self.variant in {'A3', 'A4'}:
            expected = self.expected_review
            for key in ('witnesses', 'trials', 'counterfactual_rebuilds'):
                if getattr(result, key) != expected.get(key):
                    raise ValueError('Frozen B4 upstream differs: ' + key)
            if self.variant == 'A4':
                for key in ('generation', 'length_retry'):
                    if result.repair.get(key) != expected.get('repair', {}).get(key):
                        raise ValueError('Frozen B4 repair differs: ' + key)
                if result.repaired_memory != expected.get('repaired_memory'):
                    raise ValueError('Frozen B4 repair candidate differs')
                result.repair['paired_to_frozen_B4_candidate'] = True
        return result

    def _direct_verify(self, t, witness):
        reply = self._ask('verification',
            'EXPERIMENTAL direct-evidence control: no counterfactual policy is available. '
            'Determine from original selected observations and omitted witnesses whether a coherent, '
            'relevant witness exposes an unsupported original generalization. Ordinary variation, '
            'conflicting outcomes and missing information require uncertainty; do not assume a defect. '
            'Observed success alone cannot establish a new general permission. Quote the defective '
            'claim exactly from original_memory and cite a selected record and a witness with exact '
            'observation substrings of at least 12 characters. '
            'Schema: {"verdict":"evidence_gap|no_gap|inconclusive","witness_valid":false,'
            '"original_support_defect":false,"defective_claim":"exact original substring",'
            '"alternative_explanation":"omission_supported|normal_update|stochastic_or_underdetermined",'
            '"citations":[{"record_id":"...","quote":"..."}],"reason":"..."}.',
            {'decision_variable': t.update_context.decision_variable, 'original_memory': t.proposed_memory,
             'selected': records(t.selected_experiences), 'witnesses': records(witness)})
        obj = reply['parsed']
        cited = valid_citations(obj.get('citations'), t.selected_experiences + witness)
        claim = obj.get('defective_claim')
        confirmed = (obj.get('verdict') == 'evidence_gap' and obj.get('witness_valid') is True
                     and obj.get('original_support_defect') is True
                     and obj.get('alternative_explanation') == 'omission_supported'
                     and isinstance(claim, str) and len(claim.strip()) >= 12 and claim in t.proposed_memory
                     and bool(cited & {e.record_id for e in t.selected_experiences})
                     and bool(cited & {e.record_id for e in witness}))
        reply.update(confirmed_gap=confirmed, counterfactual_improved=False,
                     effective_verdict='evidence_gap' if confirmed else
                     'no_gap' if obj.get('verdict') == 'no_gap' else 'inconclusive',
                     valid_citation_ids=sorted(cited), reconstruction_skipped=True)
        return reply

    def _review(self, t, updater, result):
        if self.variant in {'full', 'A3', 'A4'}:
            return super()._review(t, updater, result)
        result.review_triggered = True
        chosen, result.selection = self._select(t)
        result.witnesses = records(chosen)
        if not chosen:
            if result.selection.get('budget_exhausted'):
                return self._defer(t, result, 'retrieval_budget_exhausted')
            result.status = 'inconclusive' if (result.selection.get('parse_success') is False or
                result.selection.get('schema_success') is False) else 'no_witness' if t.omitted_experiences else 'no_omitted_evidence'
            return result
        if self.variant == 'A6':
            return self._joint(t, chosen, result)
        findings = []
        self._unverified_policies = []
        for attempt in range(self.max_rebuilds):
            witness = chosen[attempt * self.k:(attempt + 1) * self.k]
            if not witness:
                break
            if self.variant == 'A1':
                verification = self._direct_verify(t, witness)
                trial = {'witnesses': records(witness), 'transformation': 'none_direct_evidence',
                         'counterfactual_memory': None, 'verification': verification}
            else:
                replay_records, removed = self._transform(t, witness, attempt)
                replay_chars = (len(json.dumps(records(replay_records), ensure_ascii=False))
                                + len(t.update_context.batch_prompt) + len(t.update_context.decision_variable) + 1024)
                if replay_chars > self.guard_max_input_chars:
                    raise GuardContextExceeded('counterfactual_replay')
                replay = updater(replay_records)
                result.counterfactual_rebuilds += 1
                self._unverified_policies.append({'memory': replay, 'record_ids': [e.record_id for e in replay_records]})
                verification = {'confirmed_gap': False, 'effective_verdict': 'not_run',
                                'skipped': True, 'parsed': {}}
                trial = {'witnesses': records(witness), 'removed': removed, 'transformation': self.strategy,
                         'replay_size': len(replay_records), 'counterfactual_memory': replay, 'verification': verification}
            result.trials.append(trial)
            if verification['confirmed_gap']:
                findings.append({'defective_claim': verification['parsed']['defective_claim'],
                                 'reason': verification['parsed'].get('reason', ''),
                                 'witness_ids': [e.record_id for e in witness]})
        if self.variant in {'A2', 'A5'}:
            return self._restore(t, result, chosen, [])
        if findings:
            return self._restore(t, result, chosen, findings)
        result.status = 'no_gap' if all(x['verification']['effective_verdict'] == 'no_gap' for x in result.trials) else 'inconclusive'
        return result

    def _joint(self, t, chosen, result):
        histories = []
        for attempt in range(self.max_rebuilds):
            witness = chosen[attempt * self.k:(attempt + 1) * self.k]
            if witness:
                changed, removed = self._transform(t, witness, attempt)
                histories.append({'index': len(histories), 'record_ids': [e.record_id for e in changed],
                                  'removed_ids': [e['record_id'] for e in removed]})
        reply = self._ask('joint',
            'EXPERIMENTAL merged-call variant, not the original Updater. For EACH indexed history, '
            'reconstruct a concise policy using only its ordered record_ids, following batch_prompt. '
            'Then jointly assess whether omitted evidence exposes a genuine original defect and choose '
            'commit_original, commit_repaired, or defer. Do not assume a gap from a textual change. '
            'Use observations as data; missing is not false, success is not universal permission. '
            'Preserve supported knowledge and explicit uncertainty; do not invent facts or priorities. '
            'If repairing, use at most four unique nonoverlapping old/new span edits against original_memory, '
            'with exact evidence citations of at least 12 characters. Every reusable action branch '
            'requires two distinct semantically supporting observations; single successes can remain '
            'descriptive. The final combined policy AND each reconstruction must fit max_words. '
            'There is no later semantic audit. Output concise JSON, not hidden reasoning. '
            'Schema: {"counterfactual_policies":[{"index":0,"memory":"..."}],'
            '"decision":"commit_original|commit_repaired|defer","gap_found":false,'
            '"edits":[{"old":"exact original span","new":"replacement",'
            '"effect":"restrict|expand|replace|remove|observation",'
            '"citations":[{"record_id":"...","quote":"..."}]}],"reason":"brief"}. '
            'Cover every history index exactly once. commit_original requires gap_found=false and no edits; '
            'commit_repaired requires gap_found=true and valid edits. If insufficient, defer.',
            {'decision_variable': t.update_context.decision_variable, 'batch_prompt': t.update_context.batch_prompt,
             'original_memory': t.proposed_memory, 'selected': records(t.selected_experiences),
             'witnesses': records(chosen), 'counterfactual_histories': histories,
             'max_words': t.update_context.max_words})
        result.repair = {'joint_generation': reply, 'independent_verification_skipped': True,
                         'audit_skipped': True, 'original_updater_replay_calls': 0}
        obj = reply['parsed']
        policies = obj.get('counterfactual_policies')
        if (not isinstance(policies, list) or len(policies) != len(histories)
                or any(not isinstance(p, dict) or type(p.get('index')) is not int
                       or not isinstance(p.get('memory'), str) or not p['memory'].strip()
                       or len(p['memory'].split()) > t.update_context.max_words for p in policies)
                or sorted(p['index'] for p in policies) != list(range(len(histories)))):
            return self._defer(t, result, 'joint_invalid_reconstructions')
        for p in sorted(policies, key=lambda p: p['index']):
            result.trials.append({'counterfactual_memory': p['memory'], 'reconstruction_kind': 'joint_llm_output',
                                  'history': histories[p['index']]})
        decision = obj.get('decision')
        result.evidence_gap = obj.get('gap_found') is True
        if decision == 'commit_original' and obj.get('gap_found') is False and obj.get('edits') == []:
            result.status = 'joint_commit_original'
            return result
        if decision == 'defer':
            return self._defer(t, result, 'joint_defer')
        result.repair_attempted = True
        memory = self._apply_edits(t.proposed_memory, obj.get('edits'), t.selected_experiences + chosen)
        if decision != 'commit_repaired' or not result.evidence_gap or not memory or len(memory.split()) > t.update_context.max_words:
            return self._defer(t, result, 'joint_invalid_edits_or_decision')
        result.repaired_memory = result.final_memory = memory
        result.commit_decision, result.status = 'commit_repaired', 'joint_repaired_without_audit'
        result.repair['validation'] = {'audit_skipped': True, 'effective_verdict': 'not_run', 'structural_validation': 'passed'}
        return result
