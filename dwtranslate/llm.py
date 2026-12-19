"""Client for the BharatGen Param translation model (OpenAI-compatible API).

Request shape follows web_translate (the low-latency Param front end):
  * thinking is switched off (chat_template_kwargs.enable_thinking = false);
    with it on, every segment first generated a hidden <think> block, which
    was most of the delay;
  * max_tokens is capped at ~3x the input, so a reply that starts looping
    stops in seconds instead of running to the HTTP timeout;
  * the checkpoint's own prompt ("Translate the following English sentence
    to Hindi:\\n…"); short labels and headings say "heading" so "Types" is
    read as a noun;
  * many requests in flight at once, shared by every page being translated
    (vLLM batches them, like web_translate's 256), behind an overload guard
    that backs off when the server answers 429 / 5xx or times out;
  * an empty, truncated or looping reply is retried once with a little
    sampling and a repetition penalty; if that fails too the source text is
    kept (and not cached) for the reviewer.
"""
from __future__ import annotations

import logging
import re
import threading
import time

import requests
from requests.adapters import HTTPAdapter

from .glossary import Glossary
from .store import Store

log = logging.getLogger(__name__)

# Part of the translation-memory key: bump when prompts or request settings
# change, so old (thinking-mode, old-prompt) translations are not reused.
PROMPT_VERSION = "v2"

DEFAULT_PROMPT = "Translate the following English sentence to {lang}:\n{text}"
DEFAULT_LABEL_PROMPT = "Translate the following English heading to {lang}:\n{text}"
TAG_HINT = (
    "Keep every tag like <x id=\"1\"/> and <g id=\"2\">...</g> exactly as-is, in the "
    "right position; translate only the text (including text inside <g> tags). "
    "Keep Sanskrit terms in Devanagari. Output only the translation."
)
DEFAULT_TAG_PROMPT = "Translate the following English text to {lang}. " + TAG_HINT + "\n{text}"
DEFAULT_EXTRA_BODY = {"chat_template_kwargs": {"enable_thinking": False}}

class AdaptiveLimiter:
    """Caps model requests in flight, across every page being translated.

    Overload guard: on a 429 / 5xx / timeout the cap is halved (at most once
    every few seconds, down to `floor`); after a run of successes it creeps
    back up by one, to `ceiling`. A busy server then slows the bot down
    instead of failing requests, which would leave sentences in English.
    """

    def __init__(self, ceiling: int, floor: int = 4, cooldown: float = 5.0):
        self.ceiling = max(1, ceiling)
        self.floor = max(1, min(floor, self.ceiling))
        self.limit = self.ceiling
        self.cooldown = cooldown
        self.inflight = 0
        self.ok = 0
        self.last_cut = 0.0
        self.cv = threading.Condition()

    def __enter__(self):
        with self.cv:
            while self.inflight >= self.limit:
                self.cv.wait()
            self.inflight += 1
        return self

    def __exit__(self, *exc):
        with self.cv:
            self.inflight -= 1
            self.cv.notify()

    def overloaded(self):
        with self.cv:
            now = time.monotonic()
            if now - self.last_cut < self.cooldown or self.limit <= self.floor:
                return
            self.limit = max(self.floor, self.limit // 2)
            self.last_cut, self.ok = now, 0
            log.warning("Param server overloaded: lowering requests in flight to %d", self.limit)

    def success(self):
        with self.cv:
            self.ok += 1
            if self.limit < self.ceiling and self.ok >= self.limit:
                self.limit += 1
                self.ok = 0
                self.cv.notify()


_END_PUNCT = re.compile(r"[.!?।॥:;…]\s*$")
_PROMPT_ECHO = re.compile(r"^\s*(please\s+)?translate the following[^\n]*\n", re.I)


class ParamTranslator:
    def __init__(self, cfg: dict, store: Store, lang_code: str, lang_name: str):
        self.url = cfg["base_url"].rstrip("/") + "/chat/completions"
        self.key = cfg["api_key"]
        self.model = cfg.get("model", "param-translate")
        self.prompts = {
            "sentence": cfg.get("prompt") or DEFAULT_PROMPT,
            "label": cfg.get("label_prompt") or DEFAULT_LABEL_PROMPT,
            "tagged": cfg.get("tag_prompt") or DEFAULT_TAG_PROMPT,
        }
        self.timeout = cfg.get("timeout", 60)
        self.retries = cfg.get("retries", 4)
        self.max_chars = cfg.get("max_chars", 1500)
        self.max_tokens = cfg.get("max_tokens", 4096)
        self.temperature = cfg.get("temperature", 0.0)
        extra = cfg.get("extra_body", DEFAULT_EXTRA_BODY)
        self.extra_body = dict(extra or {})
        self.store = store
        self.lang_code, self.lang_name = lang_code, lang_name
        self.session = requests.Session()
        self.concurrency = int(cfg.get("concurrency", 64))
        self.limiter = AdaptiveLimiter(self.concurrency)
        pool = max(10, self.concurrency * 2)
        self.session.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=pool))
        self.session.mount("http://", HTTPAdapter(pool_connections=4, pool_maxsize=pool))
        self.lock = threading.Lock()
        self.calls = 0
        self.seconds = 0.0          # total model time (summed over parallel calls)
        self.failures = 0           # segments left in English after both tries
        self._think_extra = 0       # extra token budget if the server ignores enable_thinking
        self._warned_think = False
        self.glossary = Glossary.load(cfg.get("glossary"), lang_code)

    # public -----------------------------------------------------------------
    def translate(self, text: str, kind: str = "sentence") -> str:
        """kind: sentence | label | heading (plain text, maybe bracket-marked
        links) or tagged (XLIFF placeholders). Glossary terms are fixed before
        and after the model."""
        return self.glossary.fix(self._translate(self.glossary.prepare(text), kind))

    def _translate(self, text: str, kind: str) -> str:
        kind = "label" if kind == "heading" else kind
        if kind not in self.prompts:
            kind = "sentence"
        if kind != "tagged" and len(text) > self.max_chars:
            return " ".join(self._translate(c, kind) for c in self._chunks(text))
        tm_model = f"{self.model}@{PROMPT_VERSION}:{kind}"
        cached = self.store.tm_get(text, self.lang_code, tm_model)
        if cached is not None:
            return cached
        out = self._translate_uncached(text, kind)
        if out is None:
            with self.lock:
                self.failures += 1
            log.warning("no usable translation, keeping source: %r", text[:120])
            return text
        self.store.tm_put(text, self.lang_code, tm_model, out)
        return out

    # internals --------------------------------------------------------------
    def _translate_uncached(self, text: str, kind: str):
        prompt = self.prompts[kind].format(lang=self.lang_name, text=text)
        budget = min(self.max_tokens, 96 + 3 * len(text))
        echo = None
        # second, sampled try only for a reply that's empty, cut off, looping
        # or handed back untranslated; sampling otherwise invents things
        for temp, rp in ((self.temperature, None), (0.4, 1.12)):
            content, finish = self._call(prompt, budget + self._think_extra, temp, rp)
            if self._thinking_leak(content, finish):
                continue
            out = self._clean(content, text)
            if not out or finish == "length":
                continue
            if len(out) > 3 * len(text) + 60:
                continue                          # rambling, not a translation
            if out.strip() == text.strip() and text.isascii() and len(text.split()) > 2:
                echo = out
                continue                          # handed back in English
            return out
        return echo

    def _thinking_leak(self, content: str, finish) -> bool:
        """The server ignored enable_thinking: give later calls room to think."""
        if "<think>" not in content.lower():
            return False
        closed = "</think>" in content.lower()
        if closed and finish != "length":
            return False
        if not self._warned_think:
            log.warning("Param is still emitting <think> blocks; enable_thinking=false seems to be "
                        "ignored by this endpoint. Translations will be slow. Check param.extra_body.")
            self._warned_think = True
        self._think_extra = 2048
        return True

    def _call(self, prompt: str, max_tokens: int, temperature: float, repetition_penalty=None):
        """→ (content, finish_reason). Network / 429 / 5xx retried with backoff."""
        body = {"model": self.model, "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature, "max_tokens": max_tokens, "top_p": 1.0}
        if repetition_penalty:
            body["repetition_penalty"] = repetition_penalty
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        delay = 2.0
        attempt = 0
        while True:
            attempt += 1
            payload = {**body, **self.extra_body}
            t0 = time.time()
            try:
                try:
                    with self.limiter:
                        r = self.session.post(self.url, json=payload, headers=headers, timeout=self.timeout)
                except (requests.ConnectionError, requests.Timeout):
                    self.limiter.overloaded()
                    raise
                if r.status_code in (429, 502, 503, 504):
                    self.limiter.overloaded()
                if r.status_code == 400 and (self.extra_body or "repetition_penalty" in body):
                    # gateway rejects fields it doesn't know: send a plain request
                    log.warning("Param API refused extra fields (%s); retrying without %s",
                                r.text[:200], list(self.extra_body) + (["repetition_penalty"]
                                                                        if "repetition_penalty" in body else []))
                    self.extra_body = {}
                    body.pop("repetition_penalty", None)
                    attempt -= 1
                    continue
                if r.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"{r.status_code}: {r.text[:200]}")
                r.raise_for_status()
                choice = r.json()["choices"][0]
                self.limiter.success()
                content = (choice.get("message") or {}).get("content") or ""
                dt = time.time() - t0
                with self.lock:
                    self.calls += 1
                    self.seconds += dt
                if dt > 15:
                    log.info("slow Param call %.0fs finish=%s in=%d out=%d %r", dt, choice.get("finish_reason"),
                             len(prompt), len(content), prompt[-80:])
                return content, choice.get("finish_reason")
            except (requests.RequestException, KeyError, IndexError, ValueError) as e:
                if attempt >= self.retries:
                    raise
                log.warning("Param API error (attempt %d): %s; retrying in %.0fs", attempt, e, delay)
                time.sleep(delay)
                delay *= 2

    @staticmethod
    def _clean(out: str, src: str) -> str:
        out = re.sub(r"<think>.*?</think>\s*", "", out, flags=re.S | re.I)
        out = re.sub(r"<think>.*", "", out, flags=re.S | re.I).strip()     # unclosed: cut off while thinking
        out = _PROMPT_ECHO.sub("", out).strip()
        out = re.sub(r"^(translation|अनुवाद)\s*[:：]\s*", "", out, flags=re.I)
        if len(out) >= 2 and out[0] == out[-1] and out[0] in "\"'“”" and src[:1] not in "\"'“”":
            out = out[1:-1].strip()
        # model should not add line breaks inside a wikitext paragraph
        out = re.sub(r"\s*\n+\s*", " ", out)
        # labels / headings come back as sentences ("परिचय।"): drop the stop the source never had
        if out and not _END_PUNCT.search(src):
            out = re.sub(r"\s*[.।]\s*$", "", out)
        return out

    def _chunks(self, text: str) -> list[str]:
        """Split long plain text at sentence ends."""
        sentences = re.split(r"(?<=[.!?।])\s+", text)
        chunks, cur = [], ""
        for s in sentences:
            cand = (cur + " " + s).strip()
            if cur and len(cand) > self.max_chars:
                chunks.append(cur)
                cur = s
            else:
                cur = cand
        if cur:
            chunks.append(cur)
        return chunks
