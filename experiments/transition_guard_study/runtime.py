"""Read existing responses, write only a study overlay; optionally bypass local cache."""
from pathlib import Path
import tempfile

from memform.eval.core import DiskCache
from experiments.transition_guard_dataset.runtime import make_models as native_models

VERSION = 'transition-guard-study-v1'
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCES = [ROOT / '.cache' / name for name in [
    'transition_guard_p4.jsonl', 'transition_guard_dataset_free_form.jsonl',
    'transition_guard_dataset_mcq.jsonl', 'transition_guard_ablation_v3.jsonl']]
EVALUATORS = {'freeform_parser', 'freeform_judge'}


class StudyCache:
    def __init__(self, sources, overlay):
        overlay = Path(overlay)
        if any(Path(p).resolve() == overlay.resolve() for p in sources):
            raise ValueError('Study overlay must differ from all read-only sources')
        self.overlay = DiskCache(overlay)
        self.data, self.metadata = {}, {}
        self.conflicting_source_keys = 0
        for path in sources:
            if not Path(path).exists():
                continue
            cache = DiskCache(Path(path))
            for key, value in cache.data.items():
                if key not in self.data:
                    self.data[key], self.metadata[key] = value, cache.metadata.get(key, {})
                elif self.data[key] != value:
                    self.conflicting_source_keys += 1
        for key, value in self.overlay.data.items():
            if key not in self.data:
                self.data[key], self.metadata[key] = value, self.overlay.metadata.get(key, {})

    def get(self, key):
        return self.data.get(key)

    def put(self, key, text, meta):
        if key not in self.data:
            self.overlay.put(key, text, meta)
            self.data[key], self.metadata[key] = text, meta


class NoResultCache:
    """No client result reuse, including repeated identical calls within one cell."""
    data, metadata = {}, {}

    def get(self, key):
        return None

    def put(self, key, text, meta):
        pass


def make_models(config, *, events, scope, event_path, cache, base_url=None, api_key=None, cold=False):
    # Reuse exact role profiles/namespaces. The temporary factory cache never receives writes.
    with tempfile.TemporaryDirectory(prefix='study_model_factory_') as tmp:
        local = {**config, 'source_cache': str(Path(tmp) / 'empty'), 'cache': str(Path(tmp) / 'overlay')}
        models = native_models(local, base_url=base_url, api_key=api_key,
            events=events, scope=scope, event_path=event_path)
    for role, model in models.items():
        model.backend.cache = NoResultCache() if cold and role not in EVALUATORS else cache
    return models
