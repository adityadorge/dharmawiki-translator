"""Parallel pages + background saving: same drafts, faster, wiki writes one at a time."""
import copy
import re
import threading
import time

from dwtranslate.llm import AdaptiveLimiter
from dwtranslate.pipeline import Pipeline
from dwtranslate.store import Store
from .test_pipeline import CFG, SAMPLE, FakeWiki


class SlowWiki(FakeWiki):
    """Edits take time; records whether two writes ever overlapped."""

    def __init__(self, delay=0.05):
        super().__init__()
        self.delay, self.active, self.overlap = delay, 0, False
        self.lock = threading.Lock()
        self.fail = set()

    def edit(self, t, text, summary, **kw):
        with self.lock:
            self.active += 1
            self.overlap |= self.active > 1
        try:
            time.sleep(self.delay)
            if t in self.fail:
                raise RuntimeError("wiki down")
            with self.lock:
                return {"result": "Success", "newrevid": self._put(t, text, self.username)}
        finally:
            with self.lock:
                self.active -= 1


TR_DELAY = [0.01]


def slow_upper(s, kind="sentence"):
    time.sleep(TR_DELAY[0])        # a model call: waiting, not CPU (like a real HTTP request)
    return re.sub(r"(<[^>]+>)|([^<]+)", lambda m: m.group(1) or m.group(2).upper(), s)


def setup(tmp_path, name, parallel, n=8, delay=0.05):
    wiki = SlowWiki(delay)
    titles = [f"Page {i}" for i in range(n)]
    for t in titles:
        wiki._put(t, SAMPLE.replace("Ayu", t.replace(" ", "")), "Editor1")
    cfg = copy.deepcopy(CFG)
    cfg["pages"]["parallel"] = parallel
    pipe = Pipeline(cfg, wiki, Store(str(tmp_path / f"{name}.sqlite")), "hi")
    pipe.tr.translate = slow_upper
    return wiki, pipe, titles


def test_parallel_gives_same_drafts_and_never_overlaps_writes(tmp_path):
    TR_DELAY[0] = 0.03                                 # translation-bound, as on the real server
    try:
        _check_parallel(tmp_path)
    finally:
        TR_DELAY[0] = 0.01


def _check_parallel(tmp_path):
    w1, p1, titles = setup(tmp_path, "seq", parallel=1, delay=0.005)
    w4, p4, _ = setup(tmp_path, "par", parallel=4, delay=0.005)
    t0 = time.time(); r1 = p1.translate_pages(titles); seq = time.time() - t0
    t0 = time.time(); r4 = p4.translate_pages(titles); par = time.time() - t0
    assert r1 == r4 == {t: "draft-saved" for t in titles}
    for t in titles:                                   # identical output, page by page
        d = f"Translation:{t}/hi"
        assert w1.page(d)["content"] == w4.page(d)["content"]
    assert not w4.overlap                              # wiki edits stay one at a time
    # and it is faster (loose bound: Windows sleeps in ~15 ms steps, 0.6 was flaky there)
    assert par < seq * 0.85, (par, seq)


def test_saving_overlaps_translation(tmp_path):
    """With saves as slow as translation, total time ≈ max, not sum."""
    wiki, pipe, titles = setup(tmp_path, "ovl", parallel=1, n=6, delay=0.15)
    t0 = time.time()
    pipe.translate_pages(titles)
    total = time.time() - t0
    assert total < 6 * 0.15 + 6 * 0.15 * 0.8           # well under translate+save summed
    assert all(f"Translation:{t}/hi" in wiki.pages for t in titles)


def test_save_failure_is_recorded_and_others_continue(tmp_path):
    wiki, pipe, titles = setup(tmp_path, "err", parallel=2, n=3, delay=0.01)
    wiki.fail.add("Translation:Page 1/hi")
    res = pipe.translate_pages(titles)
    assert res["Page 1"] == "error" and res["Page 0"] == res["Page 2"] == "draft-saved"
    assert pipe.store.page_get("Page 1", "hi")["state"] == "error"


def test_limiter_caps_in_flight():
    lim, peak, lock = AdaptiveLimiter(5), [0], threading.Lock()

    def work():
        with lim:
            with lock:
                peak[0] = max(peak[0], lim.inflight)
            time.sleep(0.01)
    ts = [threading.Thread(target=work) for _ in range(40)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert peak[0] == 5


def test_limiter_backs_off_and_recovers():
    lim = AdaptiveLimiter(64, floor=4, cooldown=0.0)
    lim.overloaded(); assert lim.limit == 32
    lim.overloaded(); lim.overloaded(); lim.overloaded(); lim.overloaded(); assert lim.limit == 4
    lim.overloaded(); assert lim.limit == 4             # never below the floor
    for _ in range(4):
        lim.success()
    assert lim.limit == 5                               # creeps back up after successes
    burst = AdaptiveLimiter(64, cooldown=60)
    for _ in range(10):                                 # 10 errors at once halve only once
        burst.overloaded()
    assert burst.limit == 32
