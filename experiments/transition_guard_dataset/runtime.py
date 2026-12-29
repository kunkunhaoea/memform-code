"""Isolated cache and evaluator telemetry; native blind cascade is unchanged."""
import json

from memform.eval.core import CachedChatModel
from experiments.transition_guard_p4.runtime import SimulatedModel, TrackedModel
from experiments.transition_guard_ablation_v3.runtime import models_for_run

VERSION = 'dataset-aware-memory-gain-v1'
EVALUATOR_ROLES = {'freeform_parser', 'freeform_judge'}


class SyntheticFreeform(SimulatedModel):
    def invoke(self, system, user):
        if self.role == 'agent_freeform':
            return 'SYNTHETIC free-form answer: no semantic task was solved.'
        if self.role == 'freeform_parser':
            return json.dumps({'endorses_a': True, 'endorses_b': False,
                               'conditional_between': False, 'confidence': 1.0,
                               'recommended_action': 'SYNTHETIC', 'reason': 'SYNTHETIC'})
        return json.dumps({'verdict': 'A', 'confidence': 1.0, 'reason': 'SYNTHETIC'})


def make_models(config, *, base_url, api_key, events, scope, event_path):
    models = models_for_run(config, base_url=base_url, api_key=api_key,
                            events=events, scope=scope, event_path=event_path)
    if config['format'] != 'free_form':
        return models
    cache = models['agent'].backend.cache
    if config['mode'] == 'mock':
        models['agent'].backend = SyntheticFreeform('agent_freeform', cache)
    for role in sorted(EVALUATOR_ROLES):
        if config['mode'] == 'mock':
            backend = SyntheticFreeform(role, cache)
        else:
            backend = CachedChatModel(role=role, model=config['judge_model'], base_url=base_url,
                api_key=api_key, cache=cache, max_retries=0, temperature=0.0, timeout=config['timeout'],
                cache_namespace='freeform:stage2' if role == 'freeform_parser' else 'freeform:stage3',
                max_output_tokens=config['judge_max_output_tokens'], output_token_field='auto',
                thinking_mode=config['judge_thinking_mode'])
        models[role] = TrackedModel(backend, role, events, scope, event_path,
                                   mode=config['mode'], model=config['judge_model'])
    return models
