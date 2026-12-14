"""Stories and voice samples from data/voice.yaml reach the answer writer (fictional data)."""
import yaml

from job_agent.config import ConfigStore, LlmSettings
from job_agent.profile.answers import Field, JobContext
from job_agent.profile.llm import LLM, _facts


def test_voice_file_merged_and_used(data_dir):
    store = ConfigStore()
    (store.profile_path.parent / "voice.yaml").write_text(yaml.safe_dump({
        "stories": ["At ExampleCo a teammate's service dropped messages; I set up time with senior devs and we fixed it."],
        "voice_samples": ["I like building things and I learn fast."]}), encoding="utf-8")
    p = store.profile()
    assert p.stories and p.voice_samples
    assert "senior devs" in _facts(p)
    seen = []
    llm = LLM(LlmSettings(backend="none"), 10)
    llm.call = lambda prompt, **k: (seen.append(prompt(False) if callable(prompt) else prompt), None)[1]
    llm.generate(Field(key="q", label="Why do you want to work here?", type="textarea"),
                 JobContext(company="DemoCorp", title="Engineer", location="New York, NY"), p)
    assert "<candidate_voice>" in seen[0] and "I learn fast" in seen[0]
