# Local GPU model (Ollama)

The app can run part of its AI work on this PC's GPU through Ollama (`gpt-oss:20b` by default) and keeps
Claude, then ChatGPT through the Codex CLI, as the fallback. Everything goes through one function,
`LLM.call` in `job_agent/profile/llm.py`, so routing, caching and measurement all happen in one place.

## Every AI call in the app

| task | where | how often | size (tokens in → out) | runs on |
|---|---|---|---|---|
| `fit_check` | pipeline, before each application | once per application | ~2.5k → 150 | Claude: same apply decision as Claude on only 6 of 10 jobs in `llm-bench` |
| `deep_match` | resume-match scoring after each scan | up to `match.per_cycle` (25) per scan | ~3k (compact) → 600 | Claude: local scores averaged 18 points higher (max gap 42) |
| `classify` | a form label no rule matched | per unfamiliar field | ~150 → 20 | local (the same answer is reused across jobs) |
| `choose` | multiple-choice field no rule matched | per field | ~2k → 50 | local |
| `legal` | eligibility question no rule matched | per field | ~300 → 50 | local (confirmed facts only) |
| `generate` | open text questions | per field | ~2.5k → 300 | local, with the facts check below |
| `cover_letter` | jobs that ask for one | per application | ~2.5k → 700 | local, with the facts check below |
| `tailor` | resume rewording | per application | ~3k → up to 6k | Claude: prompt plus output don't fit the context |
| `insights` | after 5+ new 90+ matches | rarely | ~6k → 900 | Claude: rare, and needs the larger model's judgment |

Already deterministic, no AI: the answer rules in `profile/answers.py`, saved answers, eligibility, title and
location filters, quick match scoring, and the tailoring validator. The app makes no vision calls. CAPTCHAs
and bot checks are never solved: those sites rest and get retried later, as before.

## Safety rules for local answers

* Structured answers (`fit_check`, `deep_match`, `classify`, `choose`, `legal`) are checked against their JSON
  schema. An answer that fails the check, or that was cut off, goes to the cloud model instead.
* Free text (`generate`, `cover_letter`) is checked against the prompt it came from. A technology the
  candidate's facts don't list, a number that isn't in the facts or posting, or a name that appears nowhere
  sends the question to the cloud model instead (`job_agent/inference/grounding.py`).
* Resume tailoring stays on Claude, and its validator is unchanged.
* The endpoint must be loopback (`127.0.0.1`, `localhost`, `::1`) unless `allow_remote_endpoint` is set.
  The app talks to Ollama directly, never through a proxy.

## GPU scheduling

`job_agent/inference/scheduler.py` keeps one queue for every browser:

* `concurrency` requests on the GPU at once (default 1; raise it only if `llm-bench` shows a gain, and set
  Ollama's `OLLAMA_NUM_PARALLEL` at least as high)
* priorities: form answers that a browser is waiting on run before scoring (`priorities`)
* backpressure: past `max_queue` waiting requests, new ones go straight to the cloud
* a request that waits longer than `queue_wait_seconds` gives up its place
* identical requests in flight share one GPU run, and finished answers are cached for `cache_days`
* every request uses the same `num_ctx` and `keep_alive`, so Ollama never reloads the model for a different
  context size

## Settings (`llm.local` in data/settings.yaml)

```yaml
llm:
  local:
    enabled: true            # false = cloud only, exactly as before
    model: gpt-oss:20b
    num_ctx: 8192
    think: low
    tasks: [classify, choose, legal, generate, cover_letter]
    when_cloud_limited: []   # e.g. [generate, choose]: keep applying locally while Claude's limit resets
    fallback_to_cloud: true
    concurrency: 1
```

## Commands

* `python -m job_agent llm-status` shows whether the model is loaded and the last 24 hours of numbers.
* `python -m job_agent llm-bench` measures the model on queued jobs and compares it with the cloud model.
  `--cloud 0` skips the comparison, `--sweep 1,2,4` sets the concurrency levels to try, and
  `--num-ctx 8192` tries a larger context.
* The dashboard's Overview shows a **Local GPU model** card: local, cloud and cache answers, fallbacks,
  rejected answers, tokens per second, latency, queue, GPU, VRAM, RAM, CPU, and applications sent per hour.

## Learning over time (`llm.local.learning`)

The local model isn't retrained. It improves through the app (`job_agent/inference/learning.py`):

* **Answer memory:** answers Claude gave (after the app's checks) are kept with their question. When the
  local model meets a similar question (same options, overlapping words), the closest few go into its prompt
  as `<earlier_answers>`. The local model's own answers are never used as examples.
* **Shadow checks:** when Claude makes a call the GPU could make (fit check, resume match, option pick, field
  classification, eligibility answer), the GPU makes it too in the background at the lowest priority, and
  the answers are compared. 5% of local answers are also checked against Claude (`shadow_cloud_rate`). A local
  answer that fails its format check counts as a disagreement.
* **Routing by results:** a task moves to the GPU after `min_samples` (50) comparisons at `promote_at` (90%)
  agreement or better, and moves back to Claude if a local task drops below `demote_at` (80%). Agreement is
  measured over the last `window` (100) comparisons. `auto_route: false` keeps the configured task list.
* The dashboard's Local GPU card shows, per task, where it runs, the number of checks, agreement, and
  examples learned. `python -m job_agent llm-status` shows the same.
