"""Read frozen v2 cache; append all new responses to a separate v3 cache."""
import json
from pathlib import Path

from memform.eval.core import CachedChatModel, DiskCache
from experiments.transition_guard_p4.runtime import make_models, TrackedModel, SimulatedModel
from .guard import VERSION


class ReadThroughCache:
    def __init__(self, source: Path, overlay: Path):
        if source.resolve() == overlay.resolve():
            raise ValueError('v3 cache must differ from read-only v2 source')
        self.source, self.overlay = DiskCache(source), DiskCache(overlay)
        self.data = {**self.overlay.data, **self.source.data}
        self.metadata = {**self.overlay.metadata, **self.source.metadata}

    def get(self, key):
        return self.data.get(key)

    def put(self, key, text, meta):
        if key not in self.data:
            self.overlay.put(key, text, meta)
            self.data[key], self.metadata[key] = text, meta


class SyntheticJoint(SimulatedModel):
    def invoke(self, system, user):
        payload = json.loads(user)
        if self.role == 'joint':
            return json.dumps({'counterfactual_policies': [
                {'index': h['index'], 'memory': 'SYNTHETIC reconstruction.'}
                for h in payload['counterfactual_histories']],
                'decision': 'commit_original', 'gap_found': False, 'edits': [], 'reason': 'SYNTHETIC'})
        return json.dumps({'status': 'defer', 'edits': [], 'reason': 'SYNTHETIC'})


def models_for_run(config, *, base_url, api_key, events, scope, event_path):
    cache = ReadThroughCache(Path(config['source_cache']), Path(config['cache']))
    models = make_models(mode=config['mode'], model=config['model'], guard_model=config['guard_model'],
        base_url=base_url, api_key=api_key, cache=cache, events=events, scope=scope, event_path=event_path,
        timeout=config['timeout'], temperature=config['temperature'],
        guard_max_output_tokens=config['guard_max_output_tokens'] or None,
        guard_output_token_field=config['guard_output_token_field'],
        guard_reasoning_effort=config.get('guard_reasoning_effort'),
        agent_thinking_mode=config['agent_thinking_mode'], memory_thinking_mode=config['memory_thinking_mode'],
        guard_thinking_mode=config['guard_thinking_mode'])
    if config['mode'] == 'mock':
        models['repair'].backend = SyntheticJoint('repair', cache)
        joint = SyntheticJoint('joint', cache)
    else:
        joint = CachedChatModel(role='joint', model=config['guard_model'], base_url=base_url,
            api_key=api_key, cache=cache, max_retries=0, temperature=config['temperature'],
            timeout=config['timeout'], cache_namespace=VERSION + ':joint',
            max_output_tokens=config['guard_max_output_tokens'] or None,
            output_token_field=config['guard_output_token_field'],
            reasoning_effort=config.get('guard_reasoning_effort'), thinking_mode=config['guard_thinking_mode'])
    models['joint'] = TrackedModel(joint, 'joint', events, scope, event_path,
                                   mode=config['mode'], model=config['guard_model'])
    return models
