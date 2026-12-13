"""Local GPU inference (Ollama) behind the existing LLM facade in ``job_agent.profile.llm``.

* ``ollama``    - HTTP client for the local Ollama server (loopback only)
* ``scheduler`` - one GPU queue for all browser workers: bounded concurrency, priorities, dedup, deadlines
* ``store``     - answer cache and per-call telemetry in data/inference.sqlite
* ``schema``    - small JSON-schema check for structured answers
* ``router``    - decides local vs cloud per task and runs the local path
* ``sysstats``  - GPU / VRAM / RAM / CPU snapshot for the dashboard
"""
