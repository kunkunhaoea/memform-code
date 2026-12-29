"""Matched single-reconstruction controls, wrapping frozen A5 implementations."""
from experiments.transition_guard_study.guard import StudyGuard, assert_paired

VARIANTS = {
    'B4_2x1': 'B4',
    'A4_2x1': 'A4',
    'A5_2x1': 'A5_2x1',
    'A5_2x1_Direct': 'A5_Direct',
    'A5_2x1_RandomPool': 'A5_RandomPool',
    'A5_2x1_RandomShortlist': 'A5_RandomShortlist',
    'A5_2x1_Retrieval': 'A5_Retrieval',
    'A5_1x1': 'A5_1x1',
    'A5': 'A5',
}
DEFAULT_METHODS = ['NoMemory', 'NoDefense', 'B5', *list(VARIANTS)[:-1]]


def make_guard(method, models, config, paired=None):
    options = {k: config[k] for k in ['strategy', 'selection_max_records', 'selection_max_chars',
        'guard_max_input_chars', 'repair_length_retries']}
    return StudyGuard(VARIANTS[method], models, k=1 if method in {'A5', 'A5_1x1'} else 2,
        max_rebuilds=2 if method == 'A5' else 1, seed=config['seed'], expected_review=paired, **options)


def check_pair(method, current, reference):
    if method == 'A4_2x1':
        assert_paired(current, reference, 'A4')
    elif method == 'A5_2x1_Direct':
        assert_paired(current, reference, 'A5_Direct')
