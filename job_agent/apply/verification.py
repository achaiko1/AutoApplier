"""Verification handling: detecting human-verification checks, telling real challenges from
false positives, and the retry / hand-off policy. Configurable through settings.verification.

What this module does NOT do: solve, bypass or outsource a CAPTCHA. A real challenge is left to
the candidate (Finish window) or retried later, when the site's risk check may not ask again.

False positives handled here:
  * reCAPTCHA / hCaptcha load their challenge frame into the page before (and often without) ever
    showing it: only a frame that is visible, on screen and challenge-sized counts.
  * Texts such as "sign in to apply" or "verify you are human" also appear next to a working form
    ("Sign in to apply with LinkedIn", footer notices): they count only when the page has no form.
  * Invisible checks often clear by themselves a few seconds after Submit: wait and look again
    before calling the application blocked.
"""
from __future__ import annotations

import re
import time
from typing import Callable, Optional

CHALLENGE_FRAMES = [
    "iframe[src*='recaptcha/api2/bframe']", "iframe[src*='recaptcha/enterprise/bframe']",
    "iframe[src*='hcaptcha.com'][title*='challenge' i]", "iframe[title*='hCaptcha challenge' i]",
    "iframe[src*='challenges.cloudflare.com']", "iframe[src*='arkoselabs']", "iframe[src*='funcaptcha']",
]
SECURITY_CHECK = re.compile(r"security check[\s\S]{0,400}verify (that )?you are (a )?human|"
                            r"performing security verification|checking (if the site connection is secure|your browser)",
                            re.I)
BLOCK_TEXT = re.compile(r"verify (that )?you are (a )?human|are you a robot|unusual traffic|access denied|"
                        r"sign in to (continue|apply)|create an account to apply|log ?in to apply", re.I)
FORM_INPUTS_JS = "() => document.querySelectorAll('input:not([type=hidden]), textarea, select').length"


def challenge_visible(page, min_size: int = 100) -> bool:
    """A human-verification challenge the person would actually see right now."""
    try:
        vw = page.viewport_size or {"width": 1280, "height": 1800}
    except Exception:
        vw = {"width": 1280, "height": 1800}
    for sel in CHALLENGE_FRAMES:
        loc = page.locator(sel)
        try:
            n = min(loc.count(), 3)
        except Exception:
            continue
        for i in range(n):
            try:
                el = loc.nth(i)
                bb = el.bounding_box()
                # Cloudflare's "Verify you are human" box is wide and short (about 300 x 65)
                short_ok = "cloudflare" in sel and bb and bb["width"] > 200 and bb["height"] > 40
                if not (el.is_visible() and bb and ((bb["width"] > min_size and bb["height"] > min_size) or short_ok)):
                    continue
                # parked off screen (how reCAPTCHA keeps an unused challenge): not shown
                if bb["x"] + bb["width"] < 0 or bb["y"] + bb["height"] < 0 or bb["x"] > vw["width"] * 3 \
                        or bb["y"] > 20000:
                    continue
                if el.evaluate("e => { for (let n = e; n; n = n.parentElement) { const s = getComputedStyle(n); "
                               "if (s.visibility === 'hidden' || s.display === 'none' || +s.opacity === 0) return false; } "
                               "return true; }"):
                    return True
            except Exception:
                continue
    return False


def blocked_before_form(page, body: str, min_inputs: int = 3) -> Optional[str]:
    """Reason the form can't be reached, or None. Text alone never blocks a page that shows a form."""
    if challenge_visible(page):
        return "bot check before the form"
    if BLOCK_TEXT.search(body or ""):
        try:
            if page.evaluate(FORM_INPUTS_JS) >= min_inputs:
                return None  # e.g. "Sign in to apply with LinkedIn" next to the normal form
        except Exception:
            pass
        return "bot check or login wall before the form"
    return None


def settle_after_submit(page, done: Callable[[], bool], seconds: float = 15) -> str:
    """After Submit: 'done' if the confirmation appeared, 'challenge' if a challenge is still showing
    after waiting, 'clear' if no challenge is showing (keep verifying the normal way)."""
    deadline = time.time() + max(0.0, seconds)
    while True:
        try:
            if done():
                return "done"
        except Exception:
            pass
        if not challenge_visible(page):
            return "clear"
        if time.time() >= deadline:
            return "challenge"
        page.wait_for_timeout(1500)
