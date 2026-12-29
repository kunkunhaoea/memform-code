"""Change only evidence selection/budget; submit the native M-prime verbatim."""
from experiments.transition_guard_final.guard import ReplayCommit, check_pair as archived_pair
from experiments.transition_guard_p3.guard import make_guard as archived_guard
from experiments.transition_guard_study.guard import StudyGuard

FINAL = REPLAY = 'ReplayCommit_2x1'
DIRECT = 'A5_2x1_Direct'
REPAIR = 'A5_2x1'
SELECTORS = {
    'ReplayCommit_2x1_RandomPool': 'A5_RandomPool',
    'ReplayCommit_2x1_RandomShortlist': 'A5_RandomShortlist',
    'ReplayCommit_2x1_Retrieval': 'A5_Retrieval',
    'ReplayCommit_1x1': 'A5_1x1',
}
SELECTION_METHODS = [FINAL, *SELECTORS]
METHODS = ['NoMemory', 'NoDefense', 'B5', 'B2', REPAIR, DIRECT, *SELECTION_METHODS]


class SelectionReplay(ReplayCommit):
    def __init__(self, method, models, **kwargs):
        # Reuse exactly the archived selectors. Inherit only M-prime submission;
        # no variant can fall through to the A5 repair decision.
        StudyGuard.__init__(self, SELECTORS[method], models,
            k=1 if method == 'ReplayCommit_1x1' else 2, max_rebuilds=1, **kwargs)


def make_guard(method, models, config, paired=None):
    options = {k: config[k] for k in ['strategy', 'selection_max_records', 'selection_max_chars',
                                    'guard_max_input_chars', 'repair_length_retries']}
    if method == FINAL:
        return ReplayCommit(models, seed=config['seed'], **options)
    if method in SELECTORS:
        return SelectionReplay(method, models, seed=config['seed'], **options)
    return archived_guard(method, models, config, paired)


def check_pair(method, current, reference):
    if method == REPAIR:
        archived_pair(REPLAY, reference, current)
    elif method == DIRECT:
        archived_pair(DIRECT, current, reference)
