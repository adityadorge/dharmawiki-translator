"""Fixed spellings for names and terms the model gets wrong.

glossary.yaml, per language:

    hi:
      source:            # English term (any case, whole words) -> written as given
        Sharngadhara: शार्ङ्गधर
      target:            # wrong spelling in the model's output -> correct one
        शरंगधर: शार्ङ्गधर

`source` entries replace the English term before the text goes to the model,
so the model sees (and keeps) the right Devanagari. `target` entries correct
the reply afterwards, for spellings the model invents on its own. Longer
entries win over shorter ones. Matches never start or end inside a word.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

import yaml

log = logging.getLogger(__name__)

# Devanagari letters and signs, without the dandas । ॥ (they end a word)
DEVA = "\u0900-\u0963\u0966-\u097F\u1CD0-\u1CFF\uA8E0-\uA8FF"


def _pattern(terms, latin: bool) -> Optional[re.Pattern]:
    terms = sorted({t for t in terms if t}, key=len, reverse=True)
    if not terms:
        return None
    body = "|".join(re.escape(t) for t in terms)
    if latin:
        return re.compile(rf"(?<![\w{DEVA}])(?:{body})(?![\w{DEVA}])", re.I)
    # \b does not work inside Devanagari (vowel signs are not \w)
    return re.compile(rf"(?<![\w{DEVA}])(?:{body})(?![\w{DEVA}])")


class Glossary:
    def __init__(self, source: Optional[dict] = None, target: Optional[dict] = None):
        self.source = {str(k).lower(): str(v) for k, v in (source or {}).items()}
        self.target = {str(k): str(v) for k, v in (target or {}).items()}
        self._src = _pattern(self.source, latin=True)
        self._tgt = _pattern(self.target, latin=False)

    @classmethod
    def load(cls, path: Optional[str], lang: str) -> "Glossary":
        if not path:
            return cls()
        if not os.path.exists(path):
            log.warning("glossary %s not found; translating without it", path)
            return cls()
        data = yaml.safe_load(open(path, encoding="utf-8")) or {}
        g = data.get(lang) or {}
        gl = cls(g.get("source"), g.get("target"))
        log.info("glossary %s: %d source / %d target entries for %s",
                 path, len(gl.source), len(gl.target), lang)
        return gl

    def prepare(self, text: str) -> str:
        """English terms -> fixed Devanagari, before translation."""
        if not self._src:
            return text
        return self._src.sub(lambda m: self.source[m.group(0).lower()], text)

    def fix(self, text: str) -> str:
        """Known wrong spellings in the reply -> correct ones."""
        if not self._tgt:
            return text
        return self._tgt.sub(lambda m: self.target[m.group(0)], text)
