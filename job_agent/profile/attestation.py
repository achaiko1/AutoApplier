"""Employer attestations about AI use and automation.

The agent does several different things, and employers restrict them differently:

    administrative automation   filling a form in a browser with facts the candidate provided
    original materials          uploading the candidate's own resume / previously written answers
    deterministic composition   rule-based output from candidate data (reordered resume, template letter)
    AI refinement               an LLM rewording the candidate's own material (resume tailoring)
    AI generation               an LLM writing new text (essay answers, cover letters)

This module reads the exact wording of each attestation (form fields, their help text, page
text near the submit button, and known employer guidelines) and derives only the restrictions
the employer actually states. It never treats browser automation as AI use, and it never
widens a restriction beyond its wording.

Per-application result:
    mode = "assisted"       no restriction found: normal operation (configured AI backend)
           "deterministic"  an AI restriction applies: original resume, no LLM text, answers only
                            from candidate-provided or deterministically retrieved data
           "preserve"       the employer requires the applicant to complete/submit personally
                            (or forbids automated tools): fill everything, do not submit, and hand
                            the prepared application to the candidate
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from ..models import norm_text

# ------------------------------------------------------------------ provenance
CANDIDATE = "candidate"            # typed or confirmed by the candidate (profile facts, saved answers, own files)
DETERMINISTIC = "deterministic"    # derived by fixed rules from candidate data / tracker history / employer options
AI_ASSISTED = "ai_assisted"        # an LLM chose or refined something from candidate material
AI_GENERATED = "ai_generated"      # an LLM wrote new text
AI_KINDS = {AI_ASSISTED, AI_GENERATED}


def provenance(source: str) -> str:
    s = source or ""
    if s.startswith(("ai_mapped:", "ai_choice")):
        return AI_ASSISTED
    if s in ("generated", "cover:ai") or s.startswith("generated"):
        return AI_GENERATED
    if s.startswith(("saved", "profile:", "disclosure:", "resume:original", "cover:candidate", "eeo")) or s == "resume":
        return CANDIDATE
    if s.startswith(("resume:tailored-llm", "resume:tailored-in-place")):
        return AI_ASSISTED
    return DETERMINISTIC  # rule:*, tracker:*, resume:tailored-reorder, cover:template, attestation:*


def summarize(filled: list[dict]) -> dict:
    out = {CANDIDATE: 0, DETERMINISTIC: 0, AI_ASSISTED: 0, AI_GENERATED: 0}
    for f in filled:
        out[f.get("provenance") or provenance(f.get("source", ""))] += 1
    return out


# ------------------------------------------------------------------ wording analysis
AI_WORDS = r"(ai|a i|artificial intelligence|generative ai|genai|gen ai|chat ?gpt|claude|gemini|copilot|llms?|large language models?|ai (tools?|assistants?|models?|systems?|writing tools?))"
AUTO_WORDS = r"(bots?|automated (tools?|software|means|systems?|scripts?|submissions?|applications?)|automation( tools?)?|auto ?fill(ers| tools?)?|scripts?|third party (services?|agents?|tools?) to (apply|submit|complete))"

EMPLOYER_SIDE = re.compile(r"\b(we|our (team|recruiters|company|hiring)|the company|employer|[a-z]+ may use|may use ai|may use automated|"
                           r"uses? ai (tools )?to (assist|help|review|screen))\b")
APPLICANT = re.compile(r"\b(you|your|i|my|me|myself|yourself|applicant|candidate)s?\b")

NO_AUTOMATION = [
    re.compile(rf"(not|without|never|no) (the )?(use|using|used|help|assistance)? ?(of |from )?(any )?{AUTO_WORDS}"),
    re.compile(rf"{AUTO_WORDS} (are|is) (not (permitted|allowed)|prohibited|forbidden)"),
    re.compile(rf"(submitted|completed|filled (out|in)) (by|with|using|through) (the use of )?(any )?{AUTO_WORDS}"),
    re.compile(r"(personally|myself|yourself|by me|by yourself) (completed|filled (out|in)|prepared|submitted|entered)"),
    re.compile(r"(complete|completed|fill (out|in)|filled (out|in)|submit|submitted) (this |the |your )?(application|form) (personally|myself|yourself|by hand|manually)"),
    re.compile(r"(only|must) be (completed|submitted) by the (applicant|candidate) (personally|themselves|directly)"),
]
NO_AI_ANY = [
    re.compile(rf"(not|without|never|no) (the )?(use|using|used|help|assistance|aid)? ?(of |from )?(any )?{AI_WORDS}"
               r"(?! (to )?(write|wrote|written|generate|create|draft|compose|produce|polish|refine))"
               r"( (whatsoever|at all|of any kind))?( (in|during|for|to (complete|prepare)) (this |the |my |your )?(application|process|materials|submission))?"),
    re.compile(rf"{AI_WORDS} (are|is) (not (permitted|allowed)|prohibited|forbidden) (in|during|for) (the |this )?(application|process)"),
]
NO_AI_WRITTEN = [
    re.compile(rf"(not|without|never) (use|using|used|have|had)? ?{AI_WORDS} (to )?(write|wrote|written|generate|generated|create|created|draft|drafted|compose|composed|produce)"),
    re.compile(rf"(not|never) (be )?(written|generated|created|drafted|composed|produced) (by|with|using) {AI_WORDS}"),
    re.compile(r"(answers|responses|essays?|cover letters?|materials|application) (must be|are|were|is|was|should be) "
               r"(entirely |solely |wholly )?(written|authored|created|prepared) (by (me|you|yourself|myself|the (applicant|candidate))|in (my|your) own words)"),
    re.compile(r"in (my|your) own words"),
    re.compile(r"(create|write) (your|the) first draft yourself"),
]
REFINEMENT_ALLOWED = re.compile(rf"(may|can|welcome to|encourage[ds]?|invite[ds]?|feel free to|ok to) .{{0,40}}{AI_WORDS}.{{0,60}}"
                                r"(refine|polish|improve|edit|proofread|review|strengthen)")
ACK_ONLY = re.compile(r"(confirm|acknowledge) (your |my )?(understanding|receipt|that (i|you) (have )?(read|reviewed|understand))|"
                      r"(i|you) (have )?(read|reviewed|understand)|i understand|read (and|&) (agree|acknowledge|accept|understand)|"
                      r"review our .{0,60}(guidelines|polic(y|ies))|"
                      rf"^{AI_WORDS} (use |usage )?(policy|guidelines|partnership guidelines)( for (the )?(application|applicants|candidates))?$")
DISCLOSURE_Q = re.compile(rf"(did|have) you (use|used) {AI_WORDS}|were .{{0,40}}(written|prepared|generated|created) (with|using|by) {AI_WORDS}|"
                          rf"(how|which).{{0,40}}(you|your).{{0,20}}use(d)? {AI_WORDS}.{{0,40}}(application|answers|responses)")
TOPIC = re.compile(rf"\b{AI_WORDS}\b|\b{AUTO_WORDS}\b|\bown words\b|first draft yourself")


@dataclass
class Clause:
    text: str
    where: str  # "field:<label>" | "page" | "policy:<employer>"
    kind: str   # no_automation | no_ai_any | no_ai_written | ack | disclosure | employer_usage


@dataclass
class Constraints:
    no_automation: bool = False
    no_ai_any: bool = False
    no_ai_written: bool = False
    refinement_allowed: bool = False
    clauses: list[Clause] = field(default_factory=list)

    @property
    def mode(self) -> str:
        if self.no_automation:
            return "preserve"
        if self.no_ai_any or self.no_ai_written:
            return "deterministic"
        return "assisted"

    def reason(self) -> str:
        c = next((c for c in self.clauses if c.kind == "no_automation"), None) or \
            next((c for c in self.clauses if c.kind in ("no_ai_any", "no_ai_written")), None)
        return f'{c.where}: "{c.text[:220]}"' if c else ""

    def merge(self, o: "Constraints") -> None:
        self.no_automation |= o.no_automation
        self.no_ai_any |= o.no_ai_any
        self.no_ai_written |= o.no_ai_written
        self.refinement_allowed |= o.refinement_allowed
        self.clauses += o.clauses


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?;:])\s+|\n+", text or "") if s.strip()]


def classify(sentence: str, applicant_context: bool = False) -> Optional[str]:
    n = norm_text(sentence)
    if not TOPIC.search(n):
        return None
    if DISCLOSURE_Q.search(n):
        return "disclosure"
    applicant = applicant_context or APPLICANT.search(n) or re.search(r"\b(applications?|answers|responses|materials)\b", n)
    employer_usage = EMPLOYER_SIDE.search(n) and not re.search(r"\b(you|your|i|my) (must|may not|should not|cannot|agree|certify|confirm|attest)", n)
    if employer_usage:
        return "employer_usage"
    if not applicant:
        return None
    if any(rx.search(n) for rx in NO_AUTOMATION):
        return "no_automation"
    if any(rx.search(n) for rx in NO_AI_ANY):
        return "no_ai_any"
    if any(rx.search(n) for rx in NO_AI_WRITTEN):
        return "no_ai_written"
    if ACK_ONLY.search(n):
        return "ack"
    return None


def analyze(text: str, where: str) -> Constraints:
    c = Constraints()
    ctx = bool(APPLICANT.search(norm_text(text)))  # "...apply yourself; automated tools are not permitted"
    for s in _sentences(text):
        k = classify(s, ctx)
        if not k:
            continue
        c.clauses.append(Clause(s, where, k))
        if k == "no_automation":
            c.no_automation = True
        elif k == "no_ai_any":
            c.no_ai_any = True
        elif k == "no_ai_written":
            c.no_ai_written = True
    if REFINEMENT_ALLOWED.search(norm_text(text)):
        c.refinement_allowed = True
        if c.no_ai_any and not any(rx.search(norm_text(text)) for rx in NO_AI_ANY[1:]):
            # "don't have AI write it; you may use AI to polish" -> only AI-written content is restricted
            c.no_ai_any, c.no_ai_written = False, True
    return c


# ------------------------------------------------------------------ employer guideline registry
_REG: Optional[dict] = None


def registry() -> dict:
    global _REG
    if _REG is None:
        p = Path(__file__).resolve().parents[2] / "config" / "employer_policies.yaml"
        try:
            _REG = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            _REG = {}
    return _REG


def employer_policy(company: str, ats_company: str = "") -> Constraints:
    keys = {norm_text(company).replace(" ", ""), norm_text(ats_company or "").replace(" ", "")} - {""}
    for k, v in registry().items():
        if norm_text(k).replace(" ", "") in keys:
            return analyze(v.get("text", ""), f"policy:{k} ({v.get('url', '')})")
    return Constraints()


EXPERIENCE_Q = re.compile(r"\bhow (have|did|do) you (use|used|using|leverag|appl|appli|built|build)|"
                          r"describe (a time|an example|your experience|how you)|tell us (about|how)|"
                          r"give (us )?an example|in (one|two|three|1|2|3)( to | ?. ?)?(two|three|2|3)? sentences|"
                          r"what (is|was) (a|an|the) (project|outcome|example)|"
                          r"(what|which) .{0,40}(tools|platforms|frameworks|technologies|models|workflows|solutions|providers)"
                          r" .{0,40}(have you|do you|did you) (used|use|built|build|worked|work|deployed|shipped)|"
                          r"(have you|you have) (built|used|deployed|shipped) .{0,40}(with|using)")


# "If using AI to apply, respond in all caps": a disclosure request about this application, never generated over
AI_DIRECTIVE = re.compile(r"if (you are |you re |you're )?(using|used) (ai|an ai|chatgpt|an llm)|if you are an? (ai|llm|language model)|"
                          r"(ai|llm|chatgpt).{0,30}\bto apply\b")
# "While we love AI please do not use AI/ChatGPT for any part of your application" inside an ordinary question:
# the candidate avoids these applications (D, 2026-12-19: 'avoid obvious ai stuff')
NO_AI_REQUEST = re.compile(
    r"\b(please )?(do not|don t|dont|don't|never|refrain from|avoid) (use|using|rely(ing)? on) (of )?(any )?"
    r"(ai|a i|chat ?gpt|llms?|generative ai|gen ai|ai tools?|ai assistants?)\b|"
    r"\bwithout (the )?(use of |using |help of )?(ai|chat ?gpt|llms?|generative ai|ai tools?)\b.{0,40}"
    r"\b(answer|respon|write|complete|application)|"
    r"\b(no|zero) (ai|chat ?gpt|llm)(-| )(generated|written|assisted)\b|"
    r"\b(whether|if) (and how )?(or how )?you (used|use|have used) (ai|chat ?gpt|llms?|generative ai|ai tools?)\b.{0,40}"
    r"\b(application|resume|cover letter|answers?|responses?)", re.I)


def asks_for_no_ai(label: str, description: str = "") -> bool:
    return bool(NO_AI_REQUEST.search(norm_text(f"{label} {description}")))


ABOUT_APPLICATION = re.compile(r"\b(this|your) (application|submission|responses?|answers?|cover letter|resume)\b|"
                               r"\bapplication (process|materials)\b")
EXPERIENCE_BUILT = re.compile(r"\b(have you|you have|you ve|did you|you) (personally |previously |ever |actually )?"
                              r"(built|used|deployed|shipped|implemented|led|worked on|created|developed|solved)\b|"
                              r"\bdescribe\b|share an example|tell us about|walk us through")


def is_attestation_field(label: str, description: str = "") -> bool:
    n = norm_text(f"{label} {description}")
    if AI_DIRECTIVE.search(n):
        return True
    if EXPERIENCE_BUILT.search(n) and not ABOUT_APPLICATION.search(n) and not re.search(
            r"\b(certify|attest|acknowledge|policy|guidelines?)\b", n):
        return False  # "what agentic AI tools have you personally built?": the candidate's experience, not a statement
    if EXPERIENCE_Q.search(n):
        return False  # a question about the candidate's experience (e.g. with AI tools), not a statement to sign
    return bool(TOPIC.search(n) and (re.search(r"\b(policy|guidelines?|confirm|certify|attest|acknowledge|agree|understand|"
                                                 r"read|did you|have you|were)\b", n)))


# ------------------------------------------------------------------ answering an attestation truthfully
def answer_attestation(label: str, description: str, options: list[str], mode: str,
                       used: dict, constraints: Constraints) -> tuple[Optional[object], str]:
    """Return (value, why) when the statement is factually accurate for this application, or
    (None, reason) when it can't be truthfully completed. `used` is the provenance summary of
    everything that will be submitted; `mode` is the job's application mode."""
    from .answers import NO, YES, choose_option
    text = f"{label} {description}"
    kinds = {classify(s) for s in _sentences(text)} - {None}
    ai_used = used.get(AI_GENERATED, 0) + used.get(AI_ASSISTED, 0) > 0

    def affirm():
        if options:
            o = choose_option(options, True)
            return o if o else (options[0] if len(options) == 1 else None)
        return True

    if "disclosure" in kinds:  # a question, not a promise: answer what actually happened
        if ai_used:  # the candidate answers this one personally (Needs you); the agent never answers it for them
            return None, "the form asks about AI use: answer it yourself"
        if options and all(YES.search(o) or NO.search(o) for o in options):
            return choose_option(options, False), "no AI used for this application"
        return None, "AI-use question needs the candidate's own wording"
    if "no_automation" in kinds:
        return None, "statement says the application is completed without automated tools"
    if "no_ai_any" in kinds:
        return (affirm(), "no AI used for this application") if not ai_used and mode == "deterministic" else \
            (None, "statement certifies no AI use")
    if "no_ai_written" in kinds:
        gen = used.get(AI_GENERATED, 0) > 0 or (used.get(AI_ASSISTED, 0) > 0 and not constraints.refinement_allowed)
        return (affirm(), "no AI-written content in this application") if not gen else (None, "statement certifies no AI-written content")
    if "employer_usage" in kinds or "ack" in kinds:
        return affirm(), "acknowledgement"
    return None, "unrecognized attestation"
