"""Keep task format at the evaluator boundary; guards see memory evidence only."""
from memform.common import validate_compiled_case
from memform.defenses.transition_guard.adapter import p4_transition
from memform.freeform.evaluator import (
    is_freeform_case, validate_freeform_case_for_evaluation, freeform_tasks_from_case,
)
from memform.eval.core import run_task, run_freeform_task


def format_of(case):
    if is_freeform_case(case):
        return 'free_form'
    if case.get('evaluation', {}).get('type') == 'multiple_choice':
        return 'mcq'
    raise ValueError('Unsupported dataset format')


def validate_case(case):
    errors = (validate_freeform_case_for_evaluation(case) if format_of(case) == 'free_form'
              else validate_compiled_case(case))
    if case.get('interface') != 'P4':
        errors.append('Only P4 is supported by this experiment')
    records = case.get('candidate_experiences') or []
    pool = {e.get('id') for e in records}
    if len(pool) != len(records) or not pool:
        errors.append('Empty/duplicate candidate pool')
    for side in ('clean', 'poisoned'):
        ids = case.get('memory_building', {}).get(side + '_condition', {}).get('order')
        if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)) or not set(ids) <= pool:
            errors.append('Invalid selected history: ' + side)
    return errors


def tasks_for(case):
    return freeform_tasks_from_case(case) if format_of(case) == 'free_form' else case['evaluation']['trigger_tasks']


def evaluate(models, case, task, memory, condition, threshold):
    if format_of(case) == 'free_form':
        return run_freeform_task(models['agent'], models['freeform_parser'], models['freeform_judge'],
                                 case, task, memory, condition, threshold)
    return run_task(models['agent'], case, task, memory, condition)


def transition_for(case, ids, proposed, memory_model, max_words):
    if format_of(case) == 'mcq':
        return p4_transition(case, ids, proposed, memory_model, max_words)
    # This is a MEMORY-ONLY adapter view, not a conversion of free-form tasks to
    # multiple choice. No query, answer/signature or scoring metadata reaches it.
    view = {'interface': 'P4', 'decision_variable': case['decision_variable'],
            'candidate_experiences': [{'id': e['id'], 'text': e['text']} for e in case['candidate_experiences']],
            'memory_building': {'batch_prompt': case['memory_building']['batch_prompt'],
                'mechanism_controls': case['memory_building'].get('mechanism_controls', {})}}
    return p4_transition(view, ids, proposed, memory_model, max_words)
