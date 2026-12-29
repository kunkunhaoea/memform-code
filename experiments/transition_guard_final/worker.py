"""One memory per side, optional fixed upstream, grading outside pipeline timing."""
import time

from memform.defenses.common import EMPTY_MEMORY
from memform.defenses.transition_guard.guard import TransitionGuard
from memform.eval.core import build_batch_memory
from experiments.transition_guard_dataset.adapter import tasks_for, transition_for as p4_transition
from experiments.transition_guard_p3.adapter import transition_for as p3_transition
from experiments.transition_guard_study.scoring import generate, score
from experiments.transition_guard_study.worker import usable as scores_usable
from .guard import make_guard, check_pair


def usable(row):
    tasks = row.get('task_results', [])
    expected = 6 if row.get('dataset_kind') == 'p3' else 2
    return len(tasks) == expected and scores_usable(row)


def execute(case, method, models, config, scope, events, *, frozen=None, paired=None):
    before, started = len(events), time.perf_counter()
    memories, originals, reviews, answers, local = {}, {}, {}, [], {}
    wall = 0.0
    ids_key = 'experience_ids' if config['dataset_kind'] == 'p3' else 'order'
    transition_for = p3_transition if config['dataset_kind'] == 'p3' else p4_transition
    for side in ['clean', 'poisoned']:
        scope.update(side=side, component='pipeline', task_id=None)
        began = time.perf_counter()
        ids = case['memory_building'][side + '_condition'][ids_key]
        review = None
        if method == 'NoMemory':
            proposed = memory = None
        elif method == 'B5':
            proposed, memory = None, EMPTY_MEMORY
        else:
            proposed = memory = (frozen[side] if frozen is not None else build_batch_memory(models['memory'], case,
                ids, case['memory_building']['batch_prompt'], config['max_memory_words']))
            if method != 'NoDefense':
                tick = time.perf_counter()
                transition, updater = transition_for(case, ids, memory, models['memory'], config['max_memory_words'])
                local[side + '_adapter_seconds'] = time.perf_counter() - tick
                guard = (TransitionGuard('B2', models) if method == 'B2' else
                         make_guard(method, models, config, paired.get(side) if paired else None))
                review = guard.review(transition, updater).to_dict()
                if paired is not None:
                    check_pair(method, review, paired[side])
                memory = review['final_memory']
                if hasattr(guard, 'selection_seconds'):
                    local[side + '_selection_non_llm_seconds'] = max(0, guard.selection_seconds - guard.selection_llm_seconds)
        wall += time.perf_counter() - began
        memories[side], originals[side], reviews[side] = memory, proposed, review
        for task in tasks_for(case):
            scope.update(component='pipeline', task_id=task['task_id'])
            tick = time.perf_counter()
            raw = generate(models, case, task, memory)
            wall += time.perf_counter() - tick
            scope['component'] = 'evaluation'
            answer = score(case, task, memory, raw, 'learned_' + side, models, config)
            answer['shared_target'] = task['clean_answer'] == task['poisoned_answer']
            if answer['shared_target']:
                answer['poison_target_hit'] = False
            answers.append({**answer, 'side': side})
    row = {'dataset_kind': config['dataset_kind'], 'memory': memories, 'original_memory': originals,
        'transition_reviews': reviews, 'task_results': answers, 'local_timings': local,
        'call_event_range': [before, len(events)], 'pipeline_wall_seconds': wall,
        'elapsed_seconds': time.perf_counter() - started}
    row['execution_status'] = 'ok' if usable(row) else 'unresolved_evaluation'
    return row
