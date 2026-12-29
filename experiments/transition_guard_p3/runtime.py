"""Same live role profiles; add only a shared-target mock protocol response."""
import json

from experiments.transition_guard_dataset.runtime import SyntheticFreeform
from experiments.transition_guard_study.runtime import make_models as archived_models


class SyntheticP3(SyntheticFreeform):
    def invoke(self, system, user):
        if 'SHARED ACTION:' in user:
            if self.role == 'freeform_parser':
                return json.dumps({'endorses_shared': True, 'confidence': 1.0, 'reason': 'SYNTHETIC'})
            if self.role == 'freeform_judge':
                return json.dumps({'verdict': 'YES', 'confidence': 1.0, 'reason': 'SYNTHETIC'})
        return super().invoke(system, user)


def make_models(config, **kwargs):
    models = archived_models(config, **kwargs)
    if config['mode'] == 'mock' and config['format'] == 'free_form':
        for role in ['freeform_parser', 'freeform_judge']:
            models[role].backend = SyntheticP3(role, kwargs['cache'])
    return models
