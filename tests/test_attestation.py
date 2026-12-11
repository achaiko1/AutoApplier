import pytest

from job_agent.profile.attestation import (AI_ASSISTED, AI_GENERATED, CANDIDATE, DETERMINISTIC, analyze,
                                           answer_attestation, classify, employer_policy, provenance)


@pytest.mark.parametrize("text,kind", [
    ("I understand that Coinbase may use AI tools to assist in the application and interview process.", "employer_usage"),
    ("We use automated systems to screen applications.", "employer_usage"),
    ("I certify that I did not use AI to write my responses to these questions.", "no_ai_written"),
    ("Please confirm that your answers are in your own words.", "no_ai_written"),
    ("I certify that this application was completed without the use of any AI tools.", "no_ai_any"),
    ("I have not used ChatGPT or other AI tools in preparing this application.", "no_ai_any"),
    ("By submitting, you confirm that you personally completed this application and did not use automated tools or bots.", "no_automation"),
    ("Applications submitted by bots or automated tools will be rejected.", "no_automation"),
    ("Did you use AI tools to help write your application?", "disclosure"),
    ("You will build AI automation tools for our customers.", None),
    ("I agree to the arbitration agreement.", None),
])
def test_classify_wording(text, kind):
    assert classify(text) == kind


def test_modes_follow_the_strictest_stated_restriction_only():
    assert analyze("Coinbase may use AI tools to assist in reviewing applications.", "x").mode == "assisted"
    assert analyze("I certify that I did not use AI to write my answers.", "x").mode == "deterministic"
    assert analyze("You must complete this application yourself; automated tools are not permitted.", "x").mode == "preserve"


def test_browser_automation_is_not_ai_use():
    # a deterministic application (rules + candidate data + original resume) truthfully says "no AI used"
    used = {CANDIDATE: 10, DETERMINISTIC: 4, AI_ASSISTED: 0, AI_GENERATED: 0}
    c = analyze("I certify that this application was completed without the use of any AI tools.", "x")
    v, why = answer_attestation("I certify that this application was completed without the use of any AI tools.", "",
                                ["Yes", "No"], "deterministic", used, c)
    assert v == "Yes"


def test_never_certify_falsely():
    used = {CANDIDATE: 10, DETERMINISTIC: 4, AI_ASSISTED: 0, AI_GENERATED: 1}
    c = analyze("I certify that I did not use AI to write my responses.", "x")
    v, why = answer_attestation("I certify that I did not use AI to write my responses.", "", ["Yes", "No"], "assisted", used, c)
    assert v is None


def test_disclosure_goes_to_candidate_when_ai_was_used():
    c = analyze("", "x")
    v, why = answer_attestation("Did you use AI tools to help write your application?", "", ["Yes", "No"], "assisted",
                                {AI_GENERATED: 1}, c)
    assert v is None and "yourself" in why
    assert answer_attestation("Did you use AI tools to help write your application?", "", ["Yes", "No"], "deterministic",
                              {CANDIDATE: 5}, c)[0] == "No"


def test_automation_statement_is_never_affirmed():
    c = analyze("I confirm I personally completed this application without automated tools.", "x")
    v, why = answer_attestation("I confirm I personally completed this application without automated tools.", "",
                                ["I confirm"], "deterministic", {CANDIDATE: 3}, c)
    assert v is None and "automated" in why


def test_acknowledgement_is_completed():
    c = analyze("", "x")
    v, _ = answer_attestation("AI Policy for Application",
                              "We invite you to review our AI partnership guidelines for candidates and confirm your understanding by selecting Yes.",
                              ["Yes", "No"], "deterministic", {CANDIDATE: 3}, c)
    assert v == "Yes"


def test_anthropic_guidelines_restrict_ai_written_answers_but_allow_refinement():
    c = employer_policy("Anthropic")
    assert c.mode == "deterministic" and c.no_ai_written and not c.no_ai_any and c.refinement_allowed


@pytest.mark.parametrize("source,kind", [
    ("saved", CANDIDATE), ("profile:authorized_us", CANDIDATE), ("disclosure:non_compete", CANDIDATE),
    ("rule:privacy_ack", DETERMINISTIC), ("tracker:history", DETERMINISTIC), ("resume:original", CANDIDATE),
    ("resume:tailored-reorder", DETERMINISTIC), ("resume:tailored-llm", AI_ASSISTED), ("cover:template", DETERMINISTIC),
    ("cover:ai", AI_GENERATED), ("generated", AI_GENERATED), ("ai_mapped:profile:email", AI_ASSISTED),
])
def test_provenance(source, kind):
    assert provenance(source) == kind
