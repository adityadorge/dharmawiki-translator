"""MediaWiki client: lost sessions, dropped connections, serialised requests."""
import threading
import time

import requests

from dwtranslate import mediawiki as mw
from dwtranslate.mediawiki import MediaWiki

_real_sleep = time.sleep          # the client's sleeps are patched out below


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.headers = data, status, {}

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


class FakeServer:
    """Answers like api.php; `logged_in` flips to False to simulate a lost session."""

    def __init__(self):
        self.logged_in = False
        self.logins = 0
        self.edits = []
        self.fail_next_post = 0
        self.active = 0
        self.max_active = 0
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers = {}

    def _track(fn):
        def wrap(self, *a, **k):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                _real_sleep(0.005)
                return fn(self, *a, **k)
            finally:
                self.active -= 1
        return wrap

    @_track
    def get(self, url, params=None, timeout=None):
        if params.get("type") == "login":
            return Resp({"query": {"tokens": {"logintoken": "L"}}})
        if params.get("meta") == "tokens":
            return Resp({"query": {"tokens": {"csrftoken": "C%d" % self.logins}}})
        return Resp({"query": {"pages": []}})

    @_track
    def post(self, url, data=None, timeout=None):
        if self.fail_next_post:
            self.fail_next_post -= 1
            raise requests.exceptions.SSLError("EOF occurred in violation of protocol")
        if data["action"] == "login":
            self.logins += 1
            self.logged_in = True
            return Resp({"login": {"result": "Success", "lgusername": "ParamTranslator"}})
        if data.get("assert") == "user" and not self.logged_in:
            return Resp({"error": {"code": "assertuserfailed", "info": "not logged in"}})
        if data["token"] != "C%d" % self.logins:
            return Resp({"error": {"code": "badtoken", "info": "bad token"}})
        self.edits.append(data["title"])
        return Resp({"edit": {"result": "Success", "newrevid": len(self.edits)}})


def make(monkeypatch):
    srv = FakeServer()
    monkeypatch.setattr(mw.requests, "Session", lambda: srv)
    monkeypatch.setattr(mw.time, "sleep", lambda s: None)
    w = MediaWiki("https://w/api.php", "ParamTranslator@param", "pw", edit_delay=0)
    return srv, w


def test_lost_session_logs_in_again_and_saves(monkeypatch):
    srv, w = make(monkeypatch)
    assert w.edit("A", "x", "s")["result"] == "Success"
    srv.logged_in = False                       # the server dropped the session
    assert w.edit("B", "y", "s")["result"] == "Success"
    assert srv.edits == ["A", "B"] and srv.logins == 2


def test_dropped_connection_is_retried(monkeypatch):
    srv, w = make(monkeypatch)
    srv.fail_next_post = 2                      # SSL EOF twice, then fine
    assert w.edit("A", "x", "s")["result"] == "Success"
    assert srv.edits == ["A"]


def test_requests_never_overlap(monkeypatch):
    srv, w = make(monkeypatch)

    def work(i):
        w.get(action="query", titles=f"P{i}")
        w.edit(f"P{i}", "x", "s")

    ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert srv.max_active == 1
    assert len(srv.edits) == 8
