"""Client for the BharatGen Param translation model (OpenAI-compatible API)."""
from __future__ import annotations

import logging
import re
import time

import requests

from .store import Store
from .wikitext import tags_match

log = logging.getLogger(__name__)

TAG_HINT = (
    "Keep every tag like <x id=\"1\"/> and <g id=\"2\">...</g> exactly as-is, in the "
    "right position; translate only the text (including text inside <g> tags). "
    "Keep Sanskrit terms in Devanagari. Output only the translation."
)


class ParamTranslator:
    def __init__(self, cfg: dict, store: Store, lang_code: str, lang_name: str):
        self.url = cfg["base_url"].rstrip("/") + "/chat/completions"
        self.key = cfg["api_key"]
        self.model = cfg.get("model", "param-translate")
        self.prompt = cfg.get("prompt", "Translate to {lang}: {text}")
        self.tag_prompt = cfg.get("tag_prompt", "Translate to {lang}. " + TAG_HINT + "\n\n{text}")
        self.timeout = cfg.get("timeout", 120)
        self.retries = cfg.get("retries", 4)
        self.max_chars = cfg.get("max_chars", 1800)
        self.batch_max_chars = cfg.get("batch_max_chars", 18000)
        self.temperature = cfg.get("temperature", 0.1)
        self.batch_prompt = cfg.get(
            "batch_prompt",
            "Translate to {lang}. Each segment starts with <<<N>>> on its own line. "
            "Keep every <<<N>>> marker at the start of its translated segment, and keep every tag "
            'like <x id="1"/> and <g id="2">...</g> exactly as-is and in the right place. '
            "Keep Sanskrit words in Devanagari. Output only the translations.\n\n{text}",
        )
        self.store = store
        self.lang_code, self.lang_name = lang_code, lang_name
        self.session = requests.Session()
        self.calls = 0

    # public -----------------------------------------------------------------
    def translate(self, text: str) -> str:
        if len(text) > self.max_chars:
            return " ".join(self.translate(c) for c in self._chunks(text))
        cached = self.store.tm_get(text, self.lang_code, self.model)
        if cached is not None:
            return cached
        has_tags = "<x id=" in text or "<g id=" in text
        prompt = (self.tag_prompt if has_tags else self.prompt).format(lang=self.lang_name, text=text)
        out = self._clean(self._call(prompt), text)
        self.store.tm_put(text, self.lang_code, self.model, out)
        return out

    def translate_batch(self, texts: list[str]) -> list[str | None]:
        """Translate multiple segments in minimal API calls using <<<N>>> markers."""
        out: list[str | None] = [None] * len(texts)
        uncached: list[tuple[int, str]] = []
        for i, t in enumerate(texts):
            cached = self.store.tm_get(t, self.lang_code, self.model)
            if cached is not None:
                out[i] = cached
            elif len(t) <= self.batch_max_chars:
                uncached.append((i, t))
            else:
                out[i] = self.translate(t)

        # Group uncached segments into batches up to batch_max_chars
        batches: list[list[tuple[int, str]]] = []
        cur: list[tuple[int, str]] = []
        cur_len = 0
        for item in uncached:
            item_len = len(item[1]) + 12
            if cur and cur_len + item_len > self.batch_max_chars:
                batches.append(cur)
                cur, cur_len = [item], item_len
            else:
                cur.append(item)
                cur_len += item_len
        if cur:
            batches.append(cur)

        for batch in batches:
            if len(batch) == 1:
                idx, txt = batch[0]
                out[idx] = self.translate(txt)
                continue
            payload = "\n".join(f"<<<{idx}>>> {txt}" for idx, txt in batch)
            prompt = self.batch_prompt.format(lang=self.lang_name, text=payload)
            raw = re.sub(r"<think>.*?</think>\s*", "", self._call(prompt), flags=re.S | re.I)
            parsed: dict[int, str] = {}
            for m in re.finditer(r"^<<<(\d+)>>>\s*(.*?)(?=^<<<\d+>>>|\Z)", raw, flags=re.M | re.S):
                parsed[int(m.group(1))] = m.group(2).strip()
            for idx, orig in batch:
                if idx in parsed:
                    cleaned = self._clean(parsed[idx], orig)
                    if tags_match(orig, cleaned):
                        self.store.tm_put(orig, self.lang_code, self.model, cleaned)
                        out[idx] = cleaned
        return out

    # internals --------------------------------------------------------------
    def _call(self, prompt: str) -> str:
        body = {"model": self.model, "messages": [{"role": "user", "content": prompt}],
                "temperature": self.temperature}
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        delay = 2.0
        for attempt in range(1, self.retries + 1):
            try:
                r = self.session.post(self.url, json=body, headers=headers, timeout=self.timeout)
                if r.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"{r.status_code}: {r.text[:200]}")
                r.raise_for_status()
                self.calls += 1
                return r.json()["choices"][0]["message"]["content"]
            except (requests.RequestException, KeyError, ValueError) as e:
                if attempt == self.retries:
                    raise
                log.warning("Param API error (attempt %d): %s; retrying in %.0fs", attempt, e, delay)
                time.sleep(delay)
                delay *= 2
        raise RuntimeError("unreachable")

    @staticmethod
    def _clean(out: str, src: str) -> str:
        out = re.sub(r"<think>.*?</think>\s*", "", out, flags=re.S | re.I).strip()
        out = re.sub(r"^(translation|अनुवाद)\s*[:：]\s*", "", out, flags=re.I)
        if len(out) >= 2 and out[0] == out[-1] and out[0] in "\"'“”" and src[:1] not in "\"'“”":
            out = out[1:-1].strip()
        # model should not add line breaks inside a wikitext paragraph
        return re.sub(r"\s*\n+\s*", " ", out)

    def _chunks(self, text: str) -> list[str]:
        """Split long paragraphs at sentence ends, never inside a <g> pair."""
        sentences = re.split(r"(?<=[.!?।])\s+", text)
        chunks, cur = [], ""
        for s in sentences:
            cand = (cur + " " + s).strip()
            if cur and len(cand) > self.max_chars and cur.count("<g id=") == cur.count("</g>"):
                chunks.append(cur)
                cur = s
            else:
                cur = cand
        if cur:
            chunks.append(cur)
        return chunks
