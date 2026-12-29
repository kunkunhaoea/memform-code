"""Directly submit the exact reconstructed policy without invoking repair."""
from experiments.transition_guard_study.guard import StudyGuard, assert_paired
from experiments.transition_guard_p3.guard import make_guard as archived_guard

REPLAY = 'ReplayCommit_2x1'
FINAL = 'A5_2x1'
DIRECT = 'A5_2x1_Direct'
METHODS = ['NoMemory', 'NoDefense', 'B5', 'B2', 'B4_2x1', 'A4_2x1', FINAL, DIRECT, REPLAY]


class ReplayCommit(StudyGuard):
    def __init__(self, models, **kwargs):
        super().__init__('A5_2x1', models, **kwargs)

    def _restore(self, t, result, witness, findings):
        if result.counterfactual_rebuilds != 1 or len(result.trials) != 1:
            raise ValueError('Replay-commit expects exactly one reconstruction')
        memory = result.trials[0]['counterfactual_memory']
        result.repair = {'generation_skipped': True, 'audit_skipped': True,
                         'direct_reconstruction_submission': True}
        # Do not generate/shorten a replacement: that would no longer be exact M'.
        if not isinstance(memory, str) or not memory.strip() or len(memory.split()) > t.update_context.max_words:
            return self._defer(t, result, 'replay_commit_invalid_memory_budget')
        result.final_memory = memory
        result.commit_decision = 'commit_rebuilt'  # experiment-only outcome
        result.status = 'replay_committed_without_repair'
        return result


def make_guard(method, models, config, paired=None):
    if method != REPLAY:
        return archived_guard(method, models, config, paired)
    options = {k: config[k] for k in ['strategy', 'selection_max_records', 'selection_max_chars',
                                    'guard_max_input_chars', 'repair_length_retries']}
    return ReplayCommit(models, seed=config['seed'], **options)


def check_pair(method, current, reference):
    if method == DIRECT:
        assert_paired(current, reference, 'A5_Direct')
    elif method == 'A4_2x1':
        assert_paired(current, reference, 'A4')
    elif method == REPLAY:
        for key in ['original_memory', 'witnesses', 'trials', 'counterfactual_rebuilds']:
            if current.get(key) != reference.get(key):
                raise ValueError('Replay-commit paired upstream mismatch: ' + key)
