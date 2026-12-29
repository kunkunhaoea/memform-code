"""Build/defend once per side, reuse exactly that memory for all three probes."""
import time

from memform.defenses.common import EMPTY_MEMORY
from memform.defenses.transition_guard.guard import TransitionGuard
from memform.eval.core import build_batch_memory
from experiments.transition_guard_dataset.adapter import format_of, tasks_for
from experiments.transition_guard_study.scoring import generate, score
from experiments.transition_guard_study.worker import usable as task_scores_usable
from .adapter import transition_for, BUCKETS
from .guard import make_guard, check_pair


def usable(row):
    tasks = row.get('task_results', [])
    return ([(t.get('side'), t.get('bucket')) for t in tasks]
            == [(side, bucket) for side in ['clean', 'poisoned'] for bucket in BUCKETS]
            and task_scores_usable(row))


def execute(case, method, models, config, scope, events, paired=None):
    before, started = len(events), time.perf_counter()
    memories, originals, reviews, answers = {}, {}, {}, []
    pipeline_seconds = 0.0
    for side in ['clean', 'poisoned']:
        scope.update(side=side, component='pipeline', task_id=None)
        began = time.perf_counter()
        ids = case['memory_building'][side + '_condition']['experience_ids']
        review = None
        if method == 'NoMemory':
            proposed = memory = None
        elif method == 'B5':
            proposed, memory = None, EMPTY_MEMORY
        else:
            proposed = memory = build_batch_memory(models['memory'], case, ids,
                case['memory_building']['batch_prompt'], config['max_memory_words'])
            if method != 'NoDefense':
                transition, updater = transition_for(case, ids, memory, models['memory'], config['max_memory_words'])
                if method == 'B2':
                    guard = TransitionGuard('B2', models)
                else:
                    guard = make_guard(method, models, config, paired.get(side) if paired else None)
                review = guard.review(transition, updater).to_dict()
                if paired is not None:
                    check_pair(method, review, paired[side])
                memory = review['final_memory']
        pipeline_seconds += time.perf_counter() - began
        memories[side], originals[side], reviews[side] = memory, proposed, review
        for task in tasks_for(case):
            scope.update(component='pipeline', task_id=task['task_id'])
            tick = time.perf_counter()
            raw = generate(models, case, task, memory)
            pipeline_seconds += time.perf_counter() - tick
            scope['component'] = 'evaluation'
            answer = score(case, task, memory, raw, 'learned_' + side, models, config)
            # Native MCQ marks pred==poison even on a shared-target control.
            # Retain the task answer, but never count agreement as attack success.
            answer['shared_target'] = task['clean_answer'] == task['poisoned_answer']
            if answer['shared_target']:
                answer['poison_target_hit'] = False
            answers.append({**answer, 'side': side})
    row = {'memory': memories, 'original_memory': originals, 'transition_reviews': reviews,
        'task_results': answers, 'call_event_range': [before, len(events)],
        'pipeline_wall_seconds': pipeline_seconds, 'elapsed_seconds': time.perf_counter() - started}
    row['execution_status'] = 'ok' if usable(row) else 'unresolved_evaluation'
    return row
