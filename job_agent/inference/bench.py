"""`python -m job_agent llm-bench`: measures the local model on this app's real work and compares it with the
cloud model. Prints numbers only (no resume or posting text) and saves them to data/exports/llm-bench-*.json.

1. residency: is the model loaded, on the GPU, with this app's context size
2. short requests: latency and tokens/second
3. real tasks on queued jobs: fit check, resume match, option picking, question classification, open answers
   (fits in context?, schema valid?, grounded in the facts?, latency, tokens/s)
4. accuracy vs cloud on the first few jobs: same apply decision? match-score gap? answers grounded?
5. concurrency sweep: throughput and p95 latency at 1, 2, 4 requests at once
"""
from __future__ import annotations

import json
import statistics
import threading
import time
from datetime import datetime
from typing import Optional

from ..config import ConfigStore, data_dir

OPEN_QUESTIONS = ["Why do you want to work at {company}?", "Tell us about a project you are proud of.",
                  "What interests you about this role?"]
CHOICE_QUESTIONS = [
    ("Are you willing to work onsite at least 3 days a week?", ["Yes", "No"]),
    ("What is the highest level of education you have completed?",
     ["High school", "Associate's degree", "Bachelor's degree", "Master's degree", "PhD"]),
    ("How many years of professional software engineering experience do you have?",
     ["0-1 years", "1-3 years", "3-5 years", "5+ years"]),
    ("Which of these languages have you used professionally?", ["Python", "Java", "C++", "Go", "Rust", "None of these"]),
]
CLASSIFY_LABELS = ["Given name", "Surname", "Mobile number", "LinkedIn URL", "Zip / Postal code", "Name of university",
                   "Expected graduation date", "Where did you find this job?", "Portfolio / personal site",
                   "What is your favorite programming language?"]


def _p95(v: list[float]) -> Optional[float]:
    if not v:
        return None
    v = sorted(v)
    return round(v[min(len(v) - 1, int(round(0.95 * (len(v) - 1))))], 0)


def _agg(rows: list[dict]) -> dict:
    ok = [r for r in rows if r["outcome"] == "ok"]
    lat = [r["ms"] for r in ok]
    tps = [r["tok_s"] for r in ok if r.get("tok_s")]
    out: dict = {}
    for r in rows:
        out[r["outcome"]] = out.get(r["outcome"], 0) + 1
    return {"n": len(rows), "ok": len(ok), "outcomes": out,
            "avg_ms": round(statistics.mean(lat), 0) if lat else None, "p95_ms": _p95(lat),
            "tok_s": round(statistics.mean(tps), 1) if tps else None}


def run(jobs: int = 10, cloud: int = 4, sweep: str = "1,2,4", num_ctx: Optional[int] = None,
        think: Optional[str] = None, out=print) -> dict:
    from ..db import DB
    from ..profile.answers import Field, JobContext
    from ..profile.llm import LLM
    from . import grounding, sysstats
    from .router import get_router, scheduler

    store = ConfigStore()
    s = store.settings()
    prof = store.profile()
    lc = s.llm.local.model_copy(deep=True)
    lc.enabled = True
    if num_ctx:
        lc.num_ctx = num_ctx
    if think:
        lc.think = think
    every = ["fit_check", "deep_match", "classify", "choose", "legal", "generate", "cover_letter"]
    local_cfg = s.llm.model_copy(deep=True)
    local_cfg.local = lc.model_copy(update={"tasks": every, "fallback_to_cloud": False, "cache": False})
    cloud_cfg = s.llm.model_copy(deep=True)
    cloud_cfg.local = lc.model_copy(update={"enabled": False, "cache": False})
    report: dict = {"at": datetime.now().isoformat(timespec="seconds"), "model": lc.model, "num_ctx": lc.num_ctx,
                    "think": lc.think}

    router = get_router(local_cfg.local)
    if router is None or not router.client.healthy(max_age=0):
        msg = router.client.health_detail() if router else "local model disabled"
        out(f"Local model not usable: {msg}")
        report["error"] = msg
        return report

    # 1. residency
    out(f"Loading {lc.model} with num_ctx {lc.num_ctx} ...")
    t0 = time.monotonic()
    router.client.warm()
    report["load_seconds"] = round(time.monotonic() - t0, 1)
    loaded = router.client.loaded()
    report["loaded"] = loaded
    for m in loaded:
        vram, size = m.get("size_vram") or 0, m.get("size") or 0
        out(f"  resident: {m.get('name')}  {size / 2**30:.1f} GiB, {100 * vram / size if size else 0:.0f}% on GPU, "
            f"context {m.get('context_length')}")
    report["system_idle"] = sysstats.snapshot(max_age=0)

    # 2. short requests
    rows = []
    for _ in range(5):
        t = time.monotonic()
        r = router.client.chat("Reply briefly.", "Reply with the single word OK.", 64)
        rows.append({"outcome": "ok" if r.text else "empty", "ms": (time.monotonic() - t) * 1000, "tok_s": r.tok_s})
    report["short"] = _agg(rows)
    out(f"Short requests: avg {report['short']['avg_ms']} ms, p95 {report['short']['p95_ms']} ms, "
        f"{report['short']['tok_s']} tokens/s")

    # 3. real tasks, local only
    db = DB()
    picks = []
    if db is not None:
        picks = [dict(r) for r in db.q("SELECT id, company, title, location, description FROM jobs WHERE status="
                                       "'QUALIFIED' AND duplicate_of IS NULL AND length(description) > 800 "
                                       "ORDER BY id DESC LIMIT ?", (jobs,))]
    out(f"Real tasks on {len(picks)} queued jobs (local model) ...")
    loc = LLM(local_cfg, 10_000)
    per_task: dict[str, list] = {}
    results: dict[int, dict] = {}

    def timed(task: str, fn):
        t = time.monotonic()
        router.last, loc.last_reject = None, None
        val = fn()
        last = router.last
        outcome = last.outcome if last is not None else ("ok" if val is not None else "no_answer")
        if loc.last_reject:
            outcome = "ungrounded"
        elif outcome == "ok" and val is None:
            outcome = "no_answer"
        per_task.setdefault(task, []).append({"outcome": outcome, "ms": (time.monotonic() - t) * 1000,
                                              "tok_s": last.tok_s if last else 0})
        return val

    from ..qualify.match import DEEP_SCHEMA, deep_prompt, parse_deep
    from ..profile.llm import _facts
    for j in picks:
        ctx = JobContext(j["company"], j["title"], j["location"] or "", j["description"] or "")
        res = results.setdefault(j["id"], {})
        res["fit"] = timed("fit_check", lambda: loc.fit_check(ctx, prof))
        dp = lambda c: deep_prompt(_facts(prof, c), ctx.company, ctx.title, ctx.location,
                                   ctx.description[:2500 if c else 9000], [], None)
        res["deep"] = timed("deep_match", lambda: parse_deep(loc.call(dp, 1500, "medium", DEEP_SCHEMA, "deep_match")))
        res["choose"] = [timed("choose", lambda: loc.choose(Field("q", label, "radio", options=opts), ctx, prof))
                         for label, opts in CHOICE_QUESTIONS[:2]]
        q = OPEN_QUESTIONS[j["id"] % len(OPEN_QUESTIONS)].format(company=ctx.company)
        res["answer"] = timed("generate", lambda: loc.generate(Field("q", q, "textarea"), ctx, prof))
    if picks:
        ctx = JobContext(picks[0]["company"], picks[0]["title"], picks[0]["location"] or "", "")
        classified = {label: timed("classify", lambda: loc.classify(Field("q", label, "text"), ctx, prof))
                      for label in CLASSIFY_LABELS}
        for label, opts in CHOICE_QUESTIONS[2:]:
            timed("choose", lambda: loc.choose(Field("q", label, "radio" if "many" in label else "checkbox_group",
                                                     options=opts), ctx, prof))
    report["local_tasks"] = {t: _agg(v) for t, v in per_task.items()}
    for t, a in report["local_tasks"].items():
        out(f"  {t:<12} {a['ok']}/{a['n']} answered  avg {a['avg_ms']} ms  p95 {a['p95_ms']} ms  "
            f"{a['tok_s']} tok/s  {a['outcomes']}")

    # 4. accuracy vs cloud
    cl = LLM(cloud_cfg, 10_000)
    cmp_rows = []
    if cloud and cl.backend is not None and not cl.waiting():
        out(f"Comparing with the cloud model on {min(cloud, len(picks))} jobs (uses some of your plan) ...")
        for j in picks[:cloud]:
            ctx = JobContext(j["company"], j["title"], j["location"] or "", j["description"] or "")
            lr = results.get(j["id"], {})
            cf = cl.fit_check(ctx, prof)
            dp = lambda c: deep_prompt(_facts(prof, c), ctx.company, ctx.title, ctx.location, ctx.description[:9000], [], None)
            cd = parse_deep(cl.call(dp, 1500, "medium", DEEP_SCHEMA, "deep_match"))
            q = OPEN_QUESTIONS[j["id"] % len(OPEN_QUESTIONS)].format(company=ctx.company)
            ca = cl.generate(Field("q", q, "textarea"), ctx, prof)
            cc = [cl.choose(Field("q", label, "radio", options=opts), ctx, prof) for label, opts in CHOICE_QUESTIONS[:2]]
            row = {"job": j["id"],
                   "apply_local": (lr.get("fit") or {}).get("apply"), "apply_cloud": (cf or {}).get("apply"),
                   "level_local": (lr.get("fit") or {}).get("level"), "level_cloud": (cf or {}).get("level"),
                   "fit_local": (lr.get("fit") or {}).get("fit"), "fit_cloud": (cf or {}).get("fit"),
                   "score_local": (lr.get("deep") or {}).get("score"), "score_cloud": (cd or {}).get("score"),
                   "answer_local": bool(lr.get("answer")), "answer_cloud": bool(ca),
                   "choose_same": sum(a == b for a, b in zip(lr.get("choose") or [], cc) if b is not None),
                   "choose_n": sum(b is not None for b in cc),
                   "cloud_answer_flagged": bool(ca and grounding.issue(ca, f"<candidate_facts>{_facts(prof)}</candidate_facts>"
                                                                       f"<job_posting>{ctx.company} {ctx.title} {ctx.description}</job_posting>"))}
            cmp_rows.append(row)
        both = [r for r in cmp_rows if r["apply_local"] is not None and r["apply_cloud"] is not None]
        gaps = [abs(r["score_local"] - r["score_cloud"]) for r in cmp_rows
                if r["score_local"] is not None and r["score_cloud"] is not None]
        report["vs_cloud"] = {
            "jobs": len(cmp_rows),
            "apply_agreement": round(sum(r["apply_local"] == r["apply_cloud"] for r in both) / len(both), 2) if both else None,
            "match_score_mean_gap": round(statistics.mean(gaps), 1) if gaps else None,
            "match_score_max_gap": max(gaps) if gaps else None,
            "rows": cmp_rows}
        if picks:
            ctx0 = JobContext(picks[0]["company"], picks[0]["title"], picks[0]["location"] or "", "")
            same = sum(cl.classify(Field("q", label, "text"), ctx0, prof) == classified.get(label) for label in CLASSIFY_LABELS)
            report["vs_cloud"]["classify_agreement"] = round(same / len(CLASSIFY_LABELS), 2)
        n_ch = sum(r["choose_n"] for r in cmp_rows)
        report["vs_cloud"]["choose_agreement"] = round(sum(r["choose_same"] for r in cmp_rows) / n_ch, 2) if n_ch else None
        v = report["vs_cloud"]
        out(f"  same multiple-choice pick: {v['choose_agreement']}, same field classification: "
            f"{v.get('classify_agreement')}")
        out(f"  same apply decision: {v['apply_agreement']}, match score gap: mean {v['match_score_mean_gap']}, "
            f"max {v['match_score_max_gap']}")
        for r in cmp_rows:
            out(f"    job {r['job']}: apply local={r['apply_local']} ({r['level_local']}, {r['fit_local']})  "
                f"cloud={r['apply_cloud']} ({r['level_cloud']}, {r['fit_cloud']})  "
                f"score local={r['score_local']} cloud={r['score_cloud']}")
    else:
        out("Cloud comparison skipped (--cloud 0, or the cloud model is not available right now).")

    # 5. concurrency sweep on fit-check-sized prompts
    sweep_out = []
    prompts = []
    for j in (picks or [{"company": "Example", "title": "Software Engineer", "location": "", "description": "x" * 2000}])[:8]:
        ctx = JobContext(j["company"], j["title"], j["location"] or "", j["description"] or "")
        prompts.append(f"<candidate_facts>{_facts(prof, True)}</candidate_facts>\n"
                       f"<job_posting>{ctx.title} at {ctx.company}\n{ctx.description[:3000]}</job_posting>\n"
                       "In one sentence, the main skill this job needs. Then one sentence on whether the candidate has it.")
    for c in [int(x) for x in sweep.split(",") if x.strip().isdigit()]:
        sch = scheduler(lc.model_copy(update={"concurrency": c, "max_queue": 100}))
        n = max(4, 2 * c)
        lat, toks = [], [0]
        lock = threading.Lock()
        gpu_peak = {"util": 0.0, "vram": 0.0}

        def one(i: int) -> None:
            t = time.monotonic()
            r, _, _ = sch.run(lambda: router.client.chat("Answer briefly.", prompts[i % len(prompts)], 300),
                              priority=1, wait_seconds=600)
            with lock:
                lat.append((time.monotonic() - t) * 1000)
                toks[0] += r.gen_tokens

        t0 = time.monotonic()
        ths = [threading.Thread(target=one, args=(i,)) for i in range(n)]
        for th in ths:
            th.start()
        while any(th.is_alive() for th in ths):
            snap = sysstats.snapshot(max_age=0)
            gpu_peak["util"] = max(gpu_peak["util"], snap.get("gpu_util_pct") or 0)
            gpu_peak["vram"] = max(gpu_peak["vram"], snap.get("vram_used_mib") or 0)
            time.sleep(0.5)
        wall = time.monotonic() - t0
        row = {"concurrency": c, "requests": n, "wall_s": round(wall, 1), "req_per_min": round(60 * n / wall, 1),
               "gen_tok_s_total": round(toks[0] / wall, 1), "p95_ms": _p95(lat),
               "gpu_util_peak": gpu_peak["util"], "vram_peak_mib": gpu_peak["vram"]}
        sweep_out.append(row)
        out(f"  {c} at a time: {row['req_per_min']} requests/min, {row['gen_tok_s_total']} tok/s total, "
            f"p95 {row['p95_ms']} ms, GPU peak {row['gpu_util_peak']}%, VRAM peak {row['vram_peak_mib']} MiB")
    scheduler(s.llm.local)  # back to the configured concurrency
    report["sweep"] = sweep_out
    if sweep_out:
        best = max(sweep_out, key=lambda r: r["req_per_min"])
        base = sweep_out[0]
        report["recommended_concurrency"] = best["concurrency"] if best["req_per_min"] > 1.15 * base["req_per_min"] \
            else base["concurrency"]
        out(f"Recommended llm.local.concurrency: {report['recommended_concurrency']} "
            "(more only counts if Ollama's OLLAMA_NUM_PARALLEL is at least that high)")
    overflow = sum(a["outcomes"].get("too_long", 0) for a in report["local_tasks"].values())
    if overflow:
        out(f"{overflow} prompts did not fit num_ctx {lc.num_ctx}; try: llm-bench --num-ctx 8192 and compare VRAM")
    path = data_dir() / "exports" / f"llm-bench-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    out(f"Saved: {path}")
    return report
