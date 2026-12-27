import datetime as dt

import eo_mcp.core.wildfire as wf


def _fake_client(lines):
    class Resp:
        status_code = 200
        def iter_lines(self):
            return iter(lines)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    class Client:
        def __init__(self, *a, **k):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def stream(self, method, url):
            return Resp()

    return Client


def test_public_7d_feed_respects_day_window(monkeypatch):
    monkeypatch.delenv("MAP_KEY", raising=False)
    today = dt.datetime.now(dt.timezone.utc).date()
    d = lambda n: (today - dt.timedelta(days=n)).isoformat()
    lines = ["latitude,longitude,bright_ti4,frp,acq_date,confidence,satellite"]
    for n in range(7):
        lines.append(f"37.0,-120.0,330.0,5.0,{d(n)},n,N20")
    monkeypatch.setattr(wf.httpx, "Client", _fake_client(lines))
    status = {}
    hs = wf.fetch_firms_hotspots([-125, 32, -114, 42], days=2, status=status)
    assert sorted(h["acquisition_date"] for h in hs) == [d(1), d(0)]
    assert "5 older row(s) skipped" in status["notice"]
    hs7 = wf.fetch_firms_hotspots([-125, 32, -114, 42], days=7)
    assert len(hs7) == 7
