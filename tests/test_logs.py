import logging

from fastapi.testclient import TestClient

from ctv import logbuffer
from ctv.config import Config
from ctv.main import create_app


def test_query_filters():
    b = logbuffer.LogBuffer()
    b.add(1, "INFO", "ctv.pipeline", "Downloading video")
    b.add(2, "DEBUG", "ctv.player", "poll status")
    b.add(3, "ERROR", "ctv.targets.dlna", "TV unreachable")
    b.add(4, "INFO", "uvicorn.access", '127.0.0.1 - "POST /api/submit HTTP/1.1" 200')
    assert [r["message"] for r in b.query()] == ["Downloading video", "TV unreachable"]
    assert len(b.query(level="DEBUG")) == 3
    assert [r["id"] for r in b.query(access=True)] == [1, 3, 4]
    assert [r["message"] for r in b.query(level="WARNING")] == ["TV unreachable"]
    assert [r["message"] for r in b.query(areas=["ctv.targets"])] == ["TV unreachable"]
    assert [r["message"] for r in b.query(q="unreach")] == ["TV unreachable"]
    assert b.query(after=3, access=True)[0]["id"] == 4


def test_self_polling_requests_are_not_stored():
    b = logbuffer.LogBuffer()
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/1.1" %d',
                            ("127.0.0.1", "GET", "/api/logs?after=5", 200), None)
    b.emit(rec)
    assert b.last_id == 0


def test_preload_keeps_tracebacks_together(tmp_path):
    f = tmp_path / "ctv.log"
    f.write_text("2026-11-29 10:00:00,123 INFO ctv: started\n"
                 "2026-11-29 10:00:01,000 ERROR ctv.pipeline: job 3 failed\n"
                 "Traceback (most recent call last):\n  File \"x.py\", line 1\nValueError: bad\n"
                 "2026-11-29 10:00:02,000 CRITICAL ctv.boot: rollback FAILED\n")
    b = logbuffer.LogBuffer()
    b.preload(f)
    recs = b.query(level="DEBUG")
    assert [r["level"] for r in recs] == ["INFO", "ERROR", "CRITICAL"]
    assert recs[1]["message"].endswith("ValueError: bad") and all(r["previous"] for r in recs)


def test_logs_api_and_download(tmp_path, signin):
    with TestClient(create_app(Config(data_dir=tmp_path))) as c:
        signin(c)
        logging.getLogger("ctv.pipeline").warning("something odd with video 7")
        res = c.get("/api/logs", params={"level": "WARNING", "area": "downloads"}).json()
        assert res["records"][-1]["message"] == "something odd with video 7"
        assert c.get("/api/logs", params={"area": "tv", "level": "WARNING"}).json()["records"] == [] or all(
            not r["logger"].startswith("ctv.pipeline") for r in c.get("/api/logs", params={"area": "tv"}).json()["records"])
        assert c.post("/api/logs/debug", json={"enabled": True}).json() == {"debug": True}
        logging.getLogger("ctv.player").debug("detailed poll")
        assert any(r["message"] == "detailed poll" for r in c.get("/api/logs", params={"level": "DEBUG"}).json()["records"])
        c.post("/api/logs/debug", json={"enabled": False})
        d = c.get("/api/logs/download")
        assert d.status_code == 200 and "something odd with video 7" in d.text
        assert "attachment" in d.headers["content-disposition"]


def test_api_tokens_are_redacted_from_access_log():
    import logging as lg
    from ctv.logbuffer import RedactTokens
    rec = lg.LogRecord("uvicorn.access", lg.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                       ("1.2.3.4:5", "GET", "/api/tv/on?token=ctv_secret123&tv_id=2", "1.1", 200), None)
    RedactTokens().filter(rec)
    assert "ctv_secret" not in rec.getMessage() and "token=…&tv_id=2" in rec.getMessage()
