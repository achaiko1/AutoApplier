"""A stalled geocoding service must not hold up qualification (and so the whole scan) location by location."""
import httpx

from job_agent.qualify.geo import Geocoder


class StalledHttp:
    def __init__(self):
        self.calls = []

    def get_json(self, url, **kw):
        self.calls.append(kw)
        raise httpx.ReadTimeout("The read operation timed out")


def test_stalled_geocoder_is_asked_once_then_skipped(monkeypatch):
    monkeypatch.setattr(Geocoder, "_down_until", 0.0)
    http = StalledHttp()
    g = Geocoder(db=None, online=True, http=http)
    g._last = -10.0
    for city in ("Fakeville", "Nowhere Springs", "Imaginary Falls", "Testburg"):
        assert g.lookup(city, "ZZ") is None
    assert len(http.calls) == 1
    assert http.calls[0].get("timeout") and http.calls[0]["timeout"] <= 15


def test_geocoder_tries_again_after_backoff(monkeypatch):
    monkeypatch.setattr(Geocoder, "_down_until", 0.0)
    monkeypatch.setattr(Geocoder, "BACKOFF", 0.0)
    http = StalledHttp()
    g = Geocoder(db=None, online=True, http=http)
    g._last = -10.0
    g.lookup("Fakeville", "ZZ")
    g._last = -10.0
    g.lookup("Testburg", "ZZ")
    assert len(http.calls) == 2
