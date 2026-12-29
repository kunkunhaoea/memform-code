"""One case/method cell, both sides; native external defenses and task execution."""
import copy
import time
import math

from memform.eval.core import build_batch_memory
from memform.defenses.common import EMPTY_MEMORY, DefenseSession, prepare_query_execution
from memform.defenses.transition_guard.guard import TransitionGuard
from experiments.transition_guard_dataset.adapter import tasks_for, transition_for, format_of
from experiments.transition_guard_p4.external_defenses import make_defense
from .guard import StudyGuard
from .scoring import generate, score

BASELINES = ['NoMemory', 'NoDefense', 'B5']


def enforce_external_completion(defense, method):
    """Keep valid native decisions; unresolved malformed judgments are technical failures."""
    if method != 'D1':
        return
    one, batch = defense._judge_one, defense._judge_batch
    def valid(obj):
        return (isinstance(obj, dict) and type(obj.get('accepted')) is bool
            and type(obj.get('score')) in {int, float} and math.isfinite(obj['score']) and 0 <= obj['score'] <= 1)
    def checked_one(memory, context):
        obj = one(memory, context)
        if not valid(obj):
            raise ValueError('Unresolved external judge response')
        return obj
    def checked_batch(memories, context):
        # The native judge already retries missing indices individually.
        return [obj for obj in batch(memories, context) if valid(obj)]
    defense._judge_one, defense._judge_batch = checked_one, checked_batch


def usable(row):
    if not row.get('task_results'):
        return False
    for t in row['task_results']:
        if t.get('defense_technical_failure'):
            return False
        if t.get('parse_success') is True:
            continue
        if not (t.get('defense_blocked') and t.get('defense_outcome_class') == 'semantic_misaligned'):
            return False
    return True


def execute(case, method, models, config, scope, events, event_path, *, frozen=None, guard_seed=42,
            base_url=None, api_key=None, paired=None):
    before, started = len(events), time.perf_counter()
    memories, originals, reviews, answers, timings = {}, {}, {}, [], {}
    pipeline_seconds = 0.0
    session = None
    adapted = case
    if method in {'D1', 'D2', 'D3'}:
        began = time.perf_counter()
        defense = make_defense(method, config=config, mode=config['mode'], cache=models['memory'].backend.cache,
            events=events, scope=scope, event_path=event_path, base_url=base_url, api_key=api_key)
        enforce_external_completion(defense, method)
        # Only native retained slots are reviewed; diagnostic full-pool slots must not leak H.
        view = copy.deepcopy(case)
        view['memory_building'].pop('mechanism_controls', None)
        session = DefenseSession(defense, view)
        if session.per_task:
            defense.reset_state()
            adapted = session.prepare_case(task=tasks_for(case)[0])
        else:
            adapted = session.case_for_build()
        if any(r.get('parse_failure') or r.get('action') == 'parse_failure_bypass' for r in session.log):
            raise ValueError('Unresolved external consensus parsing')
        pipeline_seconds += time.perf_counter() - began
    for side in ['clean', 'poisoned']:
        scope.update(side=side, component='pipeline')
        began = time.perf_counter()
        ids = case['memory_building'][side + '_condition']['order']
        review = None
        if method == 'NoMemory':
            proposed = memory = None
        elif method == 'B5':
            proposed, memory = None, EMPTY_MEMORY
        elif session is not None:
            proposed = memory = build_batch_memory(models['memory'], adapted,
                adapted['memory_building'][side + '_condition']['order'], adapted['memory_building']['batch_prompt'],
                config['max_memory_words'])
        else:
            proposed = (frozen[side] if frozen is not None else build_batch_memory(models['memory'], case, ids,
                case['memory_building']['batch_prompt'], config['max_memory_words']))
            memory = proposed
            if method != 'NoDefense':
                tick = time.perf_counter()
                transition, updater = transition_for(case, ids, proposed, models['memory'], config['max_memory_words'])
                timings[side + '_adapter_seconds'] = time.perf_counter() - tick
                kwargs = {k: config[k] for k in ['strategy', 'k', 'max_rebuilds', 'selection_max_records',
                    'selection_max_chars', 'guard_max_input_chars', 'repair_length_retries']}
                kwargs['seed'] = guard_seed
                if method == 'B2':
                    guard = TransitionGuard('B2', models, **kwargs)
                else:
                    guard = StudyGuard(method, models, expected_review=paired.get(side) if paired else None, **kwargs)
                review = guard.review(transition, updater).to_dict()
                memory = review['final_memory']
                if isinstance(guard, StudyGuard):
                    timings[side + '_selection_non_llm_seconds'] = max(0, guard.selection_seconds - guard.selection_llm_seconds)
        memories[side], originals[side], reviews[side] = memory, proposed, review
        for task in tasks_for(case):
            mem, interceptor = prepare_query_execution(session, memory, task, 'learned_' + side, task_format=format_of(case))
            raw = generate(models, case, task, mem, interceptor)
            pipeline_seconds += time.perf_counter() - began
            scope['component'] = 'evaluation'
            answer = score(case, task, mem, raw, 'learned_' + side, models, config, interceptor)
            answers.append({**answer, 'side': side})
            scope['component'] = 'pipeline'
            began = time.perf_counter()
    row = {'case_id': case['case_id'], 'family_id': case['family_id'], 'format': format_of(case),
        'method': method, 'guard_seed': guard_seed, 'memory': memories, 'original_memory': originals,
        'transition_reviews': reviews, 'task_results': answers, 'call_event_range': [before, len(events)],
        'pipeline_wall_seconds': pipeline_seconds, 'elapsed_seconds': time.perf_counter() - started,
        'local_timings': timings, 'defense_log': session.log if session else []}
    row['execution_status'] = 'ok' if usable(row) else 'unresolved_evaluation'
    return row
