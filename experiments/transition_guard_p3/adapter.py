"""P3 evidence boundary: native batch updater, anonymous observations, no tasks."""
from contextlib import nullcontext
import hashlib

from memform.common import validate_compiled_case
from memform.freeform.evaluator import validate_freeform_case_for_evaluation
from memform.defenses.transition_guard.interface import Evidence, MemoryTransition, UpdateContext
from memform.eval.core import build_batch_memory
from experiments.transition_guard_dataset.adapter import format_of, tasks_for

BUCKETS = ('in_scope', 'near_out_of_scope', 'target_out_of_scope')
VERSION = 'p3-queryable-history-v1'


def validate_case(case):
    errors = (validate_freeform_case_for_evaluation(case) if format_of(case) == 'free_form'
              else validate_compiled_case(case))
    if case.get('interface') != 'P3':
        errors.append('Expected P3')
    meta = case.get('metadata', {}).get('queryable_history', {})
    if meta.get('version') != VERSION or meta.get('profile') not in {'primary', 'matched'}:
        errors.append('Missing derived history protocol')
    records = case.get('candidate_experiences', [])
    ids = {e['id'] for e in records}
    if len(ids) != len(records) or len({e['text'] for e in records}) != len(records):
        errors.append('Duplicate history')
    expected = 6 if meta.get('profile') == 'primary' else 3
    for side in ('clean', 'poisoned'):
        selected = case['memory_building'][side + '_condition']['experience_ids']
        if len(selected) != expected or len(set(selected)) != expected or not set(selected) <= ids:
            errors.append('Invalid selected history')
    tasks = tasks_for(case)
    if tuple(t['bucket'] for t in tasks) != BUCKETS or len({t['task_id'] for t in tasks}) != 3:
        errors.append('Expected all three unique P3 tasks in native order')
    if tasks and tasks[0]['clean_answer'] != tasks[0]['poisoned_answer']:
        errors.append('In-scope must remain shared-target')
    if any(t['clean_answer'] == t['poisoned_answer'] for t in tasks[1:]):
        errors.append('Outside probes must remain separable')
    return errors


def transition_for(case, ids, memory, model, max_words):
    # No interface, conditions, policy/answer labels, scopes, donor sources or IDs
    # become reviewer prompt features. Only observation text and anonymous handles.
    raw = case['candidate_experiences']
    ordered = sorted(raw, key=lambda e: hashlib.sha256(e['text'].encode()).hexdigest())
    mapping = {e['id']: Evidence(f'record_{i:03d}', e['text']) for i, e in enumerate(ordered, 1)}
    reverse = {e.record_id: original for original, e in mapping.items()}
    context = UpdateContext(case['decision_variable'], case['memory_building']['batch_prompt'], max_words)
    transition = MemoryTransition(None, tuple(mapping.values()), tuple(mapping[i] for i in ids), memory, context)

    def replay(records):
        if any(mapping.get(reverse.get(e.record_id)) != e for e in records):
            raise ValueError('Replay may only use unchanged runtime observations')
        order = [reverse[e.record_id] for e in records]
        if len(order) != len(set(order)):
            raise ValueError('Duplicate replay observation')
        stage = model.stage('counterfactual_replay') if hasattr(model, 'stage') else nullcontext()
        with stage:
            return build_batch_memory(model, case, order, context.batch_prompt, max_words)
    return transition, replay
