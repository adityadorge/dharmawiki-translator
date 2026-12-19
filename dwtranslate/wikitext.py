"""Wikitext masking / segmentation / reassembly.

Strategy
--------
1. Parse the page with mwparserfromhell.
2. Replace everything that must NOT be translated (templates, <ref>, comments,
   categories, files, tag markup, magic words ...) with XLIFF-style
   placeholders  <x id="N"/>.
3. Replace links and inline formatting ('''bold''', ''italic'', <span>…) with
   paired tags  <g id="N">display text</g>  so the text is translated *in
   context* while the link target / markup is kept.
4. Split the masked text into lines (wikitext paragraphs are lines), then into
   pieces: table cells, <br> and citations after a full stop are hard breaks,
   so the model never has to carry them. Devanagari / IAST verse lines are
   skipped; mixed headings like "परिचयः ॥ Introduction" keep the Sanskrit
   part as it is and only the English part is translated.
5. Each piece goes to the model in the lightest form that keeps its markup:
     plain text                       → the model's own prompt
     links / formatting, no nesting   → the same prompt, links marked [ ] { } « » ⟨ ⟩
                                        (the Param checkpoint keeps these; see
                                        web_translate/prompting.py)
     anything else, or marks lost     → XLIFF tags with the tag prompt
     tags lost again                  → the whole sentence translated as plain
                                        text, links put back where their
                                        translated text is found, and an HTML
                                        comment for the reviewer where not
   so a sentence is never cut into separately translated fragments.
6. Unmask.

`unmask(mask(x)) == x` is guaranteed and checked by tests.
"""
from __future__ import annotations

import itertools
import re
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

import mwparserfromhell as mwp
from mwparserfromhell.nodes import (
    Argument, Comment, ExternalLink, Heading, HTMLEntity, Tag, Template, Text, Wikilink,
)

# Tags whose whole content is copied verbatim.
PROTECTED_TAGS = {
    "ref", "references", "math", "chem", "ce", "nowiki", "pre", "syntaxhighlight",
    "source", "code", "gallery", "score", "templatedata", "graph", "mapframe",
    "embedvideo", "youtube", "evu", "widget", "drawio", "timeline", "inputbox",
    "categorytree", "includeonly", "noinclude", "onlyinclude", "html", "script", "style",
    "imagemap", "hiero",
}
# Inline formatting sent to the model as a <g> pair around its text (when it
# stays on one line), so the model moves it together with the words.
FORMAT_TAGS = {
    "b", "i", "u", "s", "em", "strong", "small", "big", "sub", "sup", "span", "font",
    "del", "ins", "mark", "abbr", "q", "cite", "dfn", "var", "kbd", "tt", "strike",
}
NON_TEXT_LINK_NS = ("category:", "file:", "image:", "media:")
INTERLANG_RE = re.compile(r"^[a-z]{2,3}(-[a-z]+)?:", re.I)
MAGIC_WORD_RE = re.compile(r"(__[A-Z]+__)")
SENTINEL = "CONTENT"

X_RE = re.compile(r'<\s*x\s+id\s*=\s*["\']?(\d+)["\']?\s*/?\s*>', re.I)
G_OPEN_RE = re.compile(r'<\s*g\s+id\s*=\s*["\']?(\d+)["\']?\s*>', re.I)
G_CLOSE_RE = re.compile(r"<\s*/\s*g\s*>", re.I)
# a <g> pair with no other <g> inside: unmasking goes innermost first
G_LEAF_RE = re.compile(r'<g id="(\d+)">((?:(?!<g id="\d+">).)*?)</g>', re.S)
ANY_TAG_RE = re.compile(r'<x id="\d+"/>|<g id="\d+">|</g>')
TOKEN_SPLIT_RE = re.compile(r'(<x id="\d+"/>|<g id="\d+">|</g>)')
X_ONE_RE = re.compile(r'<x id="(\d+)"/>')
G_ONE_RE = re.compile(r'<g id="(\d+)">')

DEVA = "\u0900-\u097F\u1CD0-\u1CFF\uA8E0-\uA8FF"
DEVANAGARI_RE = re.compile(f"[{DEVA}]")
# Devanagari words (with dandas) separated only by spaces / hyphens
DEVA_RUN_RE = re.compile(f"([{DEVA}]+(?:[\\s\\-]+[{DEVA}]+)*)")
IAST_CHARS = set("āīūṛṝḷḹṅñṭḍṇśṣḥṃṁĀĪŪṚṜḶṄÑṬḌṆŚṢḤṂ")
LETTER_RE = re.compile(r"[^\W\d_]", re.U)
LATIN_RE = re.compile(r"[A-Za-z]")


@dataclass
class Slot:
    kind: str                    # "ph" | "link" | "xlink" | "fmt"
    raw: str = ""                # verbatim wikitext for "ph"; opening markup for "fmt"
    target: str = ""             # link target / url; closing markup for "fmt"
    had_text: bool = True        # [[Target]] vs [[Target|text]]


@dataclass
class MaskedPage:
    text: str
    slots: dict[int, Slot] = field(default_factory=dict)

    def link_targets(self) -> list[str]:
        return [s.target for s in self.slots.values() if s.kind == "link"]


class Masker:
    def __init__(self) -> None:
        self.slots: dict[int, Slot] = {}

    def _new(self, slot: Slot) -> int:
        i = len(self.slots) + 1
        self.slots[i] = slot
        return i

    def ph(self, raw: str) -> str:
        if raw == "":
            return ""
        return f'<x id="{self._new(Slot("ph", raw=raw))}"/>'

    def mask(self, wikitext: str) -> MaskedPage:
        code = mwp.parse(wikitext)
        return MaskedPage(self._nodes(code), self.slots)

    # -- recursive walk ------------------------------------------------------
    def _nodes(self, code) -> str:
        out: list[str] = []
        for node in code.nodes:
            out.append(self._node(node))
        return "".join(out)

    def _node(self, node) -> str:
        if isinstance(node, Text):
            parts = MAGIC_WORD_RE.split(str(node))
            return "".join(self.ph(p) if MAGIC_WORD_RE.fullmatch(p) else p for p in parts)

        if isinstance(node, (Template, Comment, Argument, HTMLEntity)):
            return self.ph(str(node))

        if isinstance(node, Heading):
            eq = "=" * node.level
            return eq + self._nodes(node.title) + eq

        if isinstance(node, Wikilink):
            title = str(node.title)
            t = title.strip()
            if t.lower().startswith(NON_TEXT_LINK_NS) or (
                not t.startswith(":") and INTERLANG_RE.match(t) and not t.lower().startswith(("help:", "user:", "talk:"))
                and len(t.split(":")[0]) <= 3
            ):
                return self.ph(str(node))
            if node.text is not None:
                inner = self._nodes(node.text)
                had = True
            else:
                inner, had = title, False
            i = self._new(Slot("link", target=title, had_text=had))
            return f'<g id="{i}">{inner}</g>'

        if isinstance(node, ExternalLink):
            if node.brackets and node.title is not None and str(node.title).strip():
                i = self._new(Slot("xlink", target=str(node.url)))
                return f'<g id="{i}">{self._nodes(node.title)}</g>'
            return self.ph(str(node))

        if isinstance(node, Tag):
            name = str(node.tag).strip().lower()
            if (name in PROTECTED_TAGS or node.self_closing or node.contents is None
                    or not str(node.contents).strip()):
                return self.ph(str(node))
            whole = str(node)
            orig = node.contents
            node.contents = SENTINEL
            shell = str(node)
            node.contents = orig
            if shell.count(SENTINEL) != 1:
                return self.ph(whole)
            open_, close = shell.split(SENTINEL)
            if open_ + str(orig) + close != whole:
                return self.ph(whole)
            if name in FORMAT_TAGS and open_ and close and "\n" not in whole:
                i = self._new(Slot("fmt", raw=open_, target=close))
                return f'<g id="{i}">{self._nodes(orig)}</g>'
            return self.ph(open_) + self._nodes(orig) + self.ph(close)

        return self.ph(str(node))


# ---------------------------------------------------------------------------
# Tags: normalising, checking, unmasking
# ---------------------------------------------------------------------------
def normalize_tags(s: str) -> str:
    """Model output may write <x id=3 /> or < /g> etc. — normalise."""
    s = X_RE.sub(lambda m: f'<x id="{m.group(1)}"/>', s)
    s = G_OPEN_RE.sub(lambda m: f'<g id="{m.group(1)}">', s)
    s = G_CLOSE_RE.sub("</g>", s)
    return s


def tag_signature(s: str) -> tuple[list[str], list[str], int]:
    s = normalize_tags(s)
    xs = sorted(X_ONE_RE.findall(s))
    gs = sorted(G_ONE_RE.findall(s))
    closes = s.count("</g>")
    return xs, gs, closes


def _balanced(s: str) -> bool:
    depth = 0
    for t in ANY_TAG_RE.findall(s):
        if t.startswith("<g"):
            depth += 1
        elif t == "</g>":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def tags_match(src: str, tgt: str) -> bool:
    """Same placeholders, each <g> closed, pairs properly nested."""
    if tag_signature(src) != tag_signature(tgt):
        return False
    return _balanced(normalize_tags(tgt))


def unmask(text: str, slots: dict[int, Slot], link_map: Optional[dict[str, str]] = None) -> str:
    link_map = link_map or {}
    text = normalize_tags(text)

    def _x(m):
        return slots[int(m.group(1))].raw

    def _g(m):
        slot = slots[int(m.group(1))]
        inner = X_RE.sub(_x, m.group(2))
        if slot.kind == "fmt":
            return slot.raw + inner + slot.target
        if slot.kind == "xlink":
            return f"[{slot.target} {inner}]"
        target = slot.target
        mapped = link_map.get(normalize_title(target.split("#")[0]))
        if mapped:
            frag = "#" + target.split("#", 1)[1] if "#" in target else ""
            target = mapped + frag
            return f"[[{target}|{inner}]]"
        if not slot.had_text and inner == slot.target:
            return f"[[{slot.target}]]"
        return f"[[{target}|{inner}]]"

    prev = None
    while prev != text:          # innermost pairs first, so nesting unmasks cleanly
        prev = text
        text = G_LEAF_RE.sub(_g, text)
    return X_RE.sub(_x, text)


def normalize_title(t: str) -> str:
    t = t.strip().lstrip(":").replace("_", " ")
    t = re.sub(r"\s+", " ", t)
    return t[:1].upper() + t[1:] if t else t


# ---------------------------------------------------------------------------
# Segmentation
# ---------------------------------------------------------------------------
HEADING_LINE = re.compile(r"^(=+)(\s*)(.*?)(\s*)(=+)(\s*)$")
LIST_LINE = re.compile(r"^([*#:;]+\s*)(.*)$", re.S)
LEAD_TAGS = re.compile(r'^(?:\s*<x id="\d+"/>)+\s*')
TRAIL_TAGS = re.compile(r'\s*(?:<x id="\d+"/>\s*)+$')
SENT_END_RE = re.compile(r'[.!?।॥]["\'”’)\]]*\s*$')
SENT_BOUNDARY_RE = re.compile(r"(?<=[.!?।])\s+")
TABLE_SEPS = {"|", "||", "!", "!!"}
# block-level HTML breaks a sentence anyway; also a hard split point
BLOCK_TAG_RE = re.compile(r"^</?(blockquote|div|p|center|poem|ul|ol|li|dl|dt|dd|table|tr|td|th|h[1-6])\b", re.I)
EDGE_SEP_RE = re.compile(r"^([\s()\[\]|:;,.\-–—/॥।]*)(.*?)([\s()\[\]|:;,.\-–—/॥।]*)$", re.S)


def visible_text(s: str) -> str:
    return ANY_TAG_RE.sub(" ", s)


def is_translatable(s: str) -> bool:
    vis = visible_text(s)
    letters = LETTER_RE.findall(vis)
    if len(letters) < 2:
        return False
    if not LATIN_RE.search(vis):
        return False                      # already non-Latin (Devanagari verse etc.)
    deva = len(DEVANAGARI_RE.findall(vis))
    if deva / len(letters) > 0.5:
        return False
    iast = sum(1 for ch in vis if ch in IAST_CHARS)
    if iast >= 3 and iast / len(letters) > 0.06:
        return False                      # IAST transliteration of a verse
    return True


def is_label(s: str) -> bool:
    """Short text with no sentence end: a title, table cell or list label."""
    vis = visible_text(s).strip()
    return len(vis.split()) <= 4 and not SENT_END_RE.search(vis)


@dataclass
class Piece:
    text: str
    translate: bool = False
    kind: str = "sentence"           # sentence | label | heading


def _is_hard_sep(raw: str) -> bool:
    r = raw.strip()
    return r in TABLE_SEPS or r.lower().startswith("<br") or bool(BLOCK_TAG_RE.match(r))


def _split_core(core: str, slots: dict[int, Slot]) -> list[tuple[str, bool]]:
    """→ [(text, is_separator)]. Splits at top-level table-cell separators,
    <br> and block-level tags, and after citations / templates that follow a
    sentence end."""
    chunks: list[tuple[str, bool]] = []
    cur, depth = "", 0
    for p in TOKEN_SPLIT_RE.split(core):
        if not p:
            continue
        if p.startswith("<g "):
            depth += 1
        elif p == "</g>":
            depth -= 1
        else:
            m = X_ONE_RE.fullmatch(p)
            if m and depth == 0:
                slot = slots.get(int(m.group(1)))
                if slot and _is_hard_sep(slot.raw):
                    chunks += [(cur, False), (p, True)]
                    cur = ""
                    continue
                if SENT_END_RE.search(visible_text(cur)) and visible_text(cur).strip():
                    chunks.append((cur + p, False))
                    cur = ""
                    continue
        cur += p
    chunks.append((cur, False))
    return [c for c in chunks if c[0]]


def _split_long(core: str, max_chars: int) -> list[str]:
    """Split text longer than max_chars at top-level sentence ends."""
    if len(core) <= max_chars:
        return [core]
    out, start, cur_start = [], 0, 0
    for m in SENT_BOUNDARY_RE.finditer(core):
        head = core[:m.start()]
        if head.count("<g id=") != head.count("</g>"):
            continue                      # inside a link / formatting pair
        if m.start() - cur_start > max_chars and start > cur_start:
            out.append(core[cur_start:start])
            cur_start = start
        start = m.end()
    out.append(core[cur_start:])
    return [c for c in out if c]


def split_sentences(core: str) -> list[str]:
    """Split at sentence ends outside link / formatting pairs; whitespace
    between sentences is dropped (joined back with one space)."""
    out, cur_start = [], 0
    for m in SENT_BOUNDARY_RE.finditer(core):
        head = core[:m.start()]
        if head.count("<g id=") != head.count("</g>"):
            continue
        out.append(core[cur_start:m.start()])
        cur_start = m.end()
    out.append(core[cur_start:])
    return [s for s in out if s.strip()]


def _trim(chunk: str) -> tuple[str, str, str]:
    """Move leading / trailing placeholders and whitespace out of the text."""
    prefix = suffix = ""
    lead = LEAD_TAGS.match(chunk)
    if lead:
        prefix, chunk = lead.group(0), chunk[lead.end():]
    trail = TRAIL_TAGS.search(chunk)
    if trail:
        suffix, chunk = trail.group(0), chunk[:trail.start()]
    stripped = chunk.strip()
    if stripped:
        i = chunk.index(stripped)
        prefix += chunk[:i]
        suffix = chunk[i + len(stripped):] + suffix
    else:
        prefix += chunk
    return prefix, stripped, suffix


def split_mixed(core: str, kind: str) -> Optional[list[Piece]]:
    """"परिचयः ॥ Introduction" → [kept "परिचयः ॥ ", translate "Introduction"].
    None if the text isn't a Devanagari + English mix that splits cleanly."""
    vis = visible_text(core)
    if not DEVANAGARI_RE.search(vis) or not LATIN_RE.search(vis):
        return None
    parts = DEVA_RUN_RE.split(core)
    pieces: list[Piece] = []
    any_tr = False
    for i, part in enumerate(parts):
        if not part:
            continue
        if i % 2 == 1:                       # a Devanagari run: kept as it is
            pieces.append(Piece(part))
            continue
        if not _balanced(part) or part.count("<g id=") != part.count("</g>"):
            return None                      # a link spans both scripts: translate it whole
        m = EDGE_SEP_RE.match(part)
        lead, mid, trail = m.group(1), m.group(2), m.group(3)
        if mid and is_translatable(mid):
            any_tr = True
            pieces += [Piece(lead), Piece(mid, True, kind), Piece(trail)]
        else:
            pieces.append(Piece(part))
    return [p for p in pieces if p.text] if any_tr else None


def segment_line(line: str, slots: Optional[dict[int, Slot]] = None, max_chars: int = 1800) -> list[Piece]:
    """One masked line → pieces (verbatim or to translate), in order."""
    slots = slots or {}
    m = HEADING_LINE.match(line)
    heading = bool(m and len(m.group(1)) == len(m.group(5)))
    if heading:
        prefix, core, suffix = m.group(1) + m.group(2), m.group(3), m.group(4) + m.group(5) + m.group(6)
    else:
        lm = LIST_LINE.match(line)
        prefix, core, suffix = (lm.group(1), lm.group(2), "") if lm else ("", line, "")

    pieces = [Piece(prefix)]
    for chunk, is_sep in _split_core(core, slots):
        if is_sep:
            pieces.append(Piece(chunk))
            continue
        for part in _split_long(chunk, max_chars):
            pre, text, post = _trim(part)
            pieces.append(Piece(pre))
            if text:
                kind = "heading" if heading else ("label" if is_label(text) else "sentence")
                mixed = split_mixed(text, kind) if kind != "sentence" else None
                if mixed:
                    pieces += mixed
                else:
                    pieces.append(Piece(text, is_translatable(text), kind))
            pieces.append(Piece(post))
    pieces.append(Piece(suffix))
    return [p for p in pieces if p.text]


# ---------------------------------------------------------------------------
# Translating one piece
# ---------------------------------------------------------------------------
# translate(text, kind) -> translation; kind is "sentence", "label", "heading"
# (plain text, links possibly marked with brackets) or "tagged" (XLIFF tags).
TranslateFn = Callable[[str, str], str]

MARKS = [("[", "]"), ("{", "}"), ("«", "»"), ("⟨", "⟩")]
MARK_CHARS = set("".join(a + b for a, b in MARKS))


@dataclass
class Marked:
    text: str
    ids: list[str]


def to_marks(core: str) -> Optional[Marked]:
    """Links / formatting as bracket marks, when there are at most four pairs,
    none nested, no other placeholders and no brackets of the text's own."""
    if X_ONE_RE.search(core) or MARK_CHARS & set(core):
        return None
    ids: list[str] = []
    out, depth = [], 0
    for p in TOKEN_SPLIT_RE.split(core):
        if p.startswith("<g "):
            depth += 1
            if depth > 1 or len(ids) >= len(MARKS):
                return None
            ids.append(G_ONE_RE.fullmatch(p).group(1))
            out.append(MARKS[len(ids) - 1][0])
        elif p == "</g>":
            depth -= 1
            out.append(MARKS[len(ids) - 1][1])
        else:
            out.append(p)
    return Marked("".join(out), ids) if ids else None


def from_marks(out: str, mk: Marked) -> Optional[str]:
    """Marks back to <g> tags; None unless every pair came back once, in
    order of opening and closing, not crossing, with text inside."""
    spans = []
    for k in range(len(mk.ids)):
        o, c = MARKS[k]
        if out.count(o) != 1 or out.count(c) != 1:
            return None
        a, b = out.index(o), out.index(c)
        if b < a or not out[a + 1:b].strip():
            return None
        spans.append((a, b, k))
    spans.sort()
    for (a1, b1, _), (a2, _, _) in zip(spans, spans[1:]):
        if a2 < b1:
            return None                       # nested or crossing
    for a, b, k in sorted(spans, reverse=True):
        out = out[:a] + f'<g id="{mk.ids[k]}">' + out[a + 1:b] + "</g>" + out[b + 1:]
    return out


class Notes:
    """New placeholders for reviewer comments, allocated thread-safely."""

    def __init__(self, slots: dict[int, Slot]):
        self.slots = slots
        self.ids = itertools.count(max(slots, default=0) + 1)
        self.lock = threading.Lock()
        self.count = 0

    def add(self, comment: str) -> str:
        comment = comment.replace("--", "–")
        with self.lock:
            i = next(self.ids)
            self.slots[i] = Slot("ph", raw=f"<!-- {comment} -->")
            self.count += 1
        return f'<x id="{i}"/>'


def _plain(core: str) -> str:
    """Text with placeholders removed and pairs unwrapped."""
    s = X_ONE_RE.sub("", core)
    s = G_OPEN_RE.sub("", s).replace("</g>", "")
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def _depth_at(s: str, pos: int) -> int:
    head = s[:pos]
    return head.count("<g id=") - head.count("</g>")


# one Devanagari letter / sign; the dandas । ॥ end a word
DEVA_CH_RE = re.compile("[\u0900-\u0963\u0966-\u097F\u1CD0-\u1CFF\uA8E0-\uA8FF]")
# vowel signs, virama, visarga, anusvara, candrabindu, nukta: inflection that
# the model often changes (प्रकृतिः → प्रकृति, दोषाः → दोष)
_DEVA_ENDINGS = re.compile("(?:[\u0900-\u0903\u093A-\u094F\u0962\u0963]|ाएँ|एँ|ें|ों|ाँ)+$")
_WORD_STOP = set(" \t,;:।॥()[]{}\"'“”‘’/|")
ENG_DEVA_RE = re.compile(f"^(?P<eng>[^({DEVA}]*?)\\s*\\(\\s*(?P<deva>[{DEVA}][^()]*?)\\s*\\)?\\s*$")


def _stem(w: str) -> str:
    """Drop inflectional endings, keeping at least two letters."""
    s = _DEVA_ENDINGS.sub("", w)
    return s if len(s) >= 2 else w


def _free_at(out: str, i: int, j: int) -> bool:
    """out[i:j] is plain text: not inside a pair or a tag, contains no tag."""
    if "<" in out[i:j] or ">" in out[i:j]:
        return False
    if out.rfind("<", 0, i) > out.rfind(">", 0, i):
        return False
    return _depth_at(out, i) == 0


def _deva_word_end(out: str, j: int) -> int:
    while j < len(out) and DEVA_CH_RE.match(out[j]):
        j += 1
    return j


def _find_span(out: str, c: str, prefix: bool = False) -> Optional[tuple[int, int]]:
    """First occurrence of c in out that starts a word and is plain text.
    prefix=True: c may be the start of a longer Devanagari word, which is
    then wrapped whole (दोष → दोषों)."""
    if not c or "<" in c:
        return None
    start = 0
    while True:
        i = out.find(c, start)
        if i < 0:
            return None
        start = i + 1
        if i > 0 and (DEVA_CH_RE.match(out[i - 1]) or out[i - 1].isalnum()):
            continue                                  # middle of a word (मल in कमल)
        j = i + len(c)
        if DEVA_CH_RE.match(c[-1]):
            k = _deva_word_end(out, j)
            if k > j and not prefix:
                continue
            j = k
        elif j < len(out) and out[j].isalnum():
            continue
        if _free_at(out, i, j):
            return i, j


def _paren_span(out: str, eng: str, deva: str) -> Optional[tuple[int, int]]:
    """For a link shown as "Bala (बलम्)": find "(बलम्)" (or "(बल)") in the
    translation and wrap it together with the word(s) just before it, which
    are the translated English part: "बल (बलम्)"."""
    nwords = max(1, min(3, len(eng.split())))
    for v in dict.fromkeys([deva, _stem(deva)]):
        start = 0
        while True:
            i = out.find("(" + v, start)
            if i < 0:
                break
            start = i + 1
            inner_j = _deva_word_end(out, i + 1 + len(v))
            j = inner_j
            close = out.find(")", j)
            if close >= 0 and close - j <= 3 and "(" not in out[j:close]:
                j = close + 1

            def word_before(pos: int) -> int:
                b = pos
                while b > 0 and out[b - 1] not in _WORD_STOP and out[b - 1] != ">":
                    b -= 1
                return b

            e = i
            while e > 0 and out[e - 1] == " ":
                e -= 1
            a = word_before(e)
            # Take the word(s) before "(" only if they look like the term itself
            # ("बल (बलम्)"); "शक्ति (अग्निः)" is another word: link just "अग्निः".
            if a < e and out[a:a + 2] == v[:2]:
                words = 1
                while words < nwords and a > 1 and out[a - 1] == " " and out[a - 2] not in _WORD_STOP:
                    a, words = word_before(a - 1), words + 1
                if _free_at(out, a, j):
                    return a, j
            if _free_at(out, i + 1, inner_j):
                return i + 1, inner_j
    return None


def link_spans(out: str, disp: str, label: Optional[str]) -> Optional[tuple[int, int]]:
    """Where to put a link back in a plain translation, trying the exact
    texts first and inflected / parenthesised forms after."""
    for c in dict.fromkeys(x.strip() for x in (label, disp) if x and x.strip()):
        sp = _find_span(out, c)
        if sp:
            return sp
    m = ENG_DEVA_RE.match(disp)
    if m and m.group("eng").strip():
        sp = _paren_span(out, m.group("eng"), m.group("deva").strip())
        if sp:
            return sp
    stems = []
    for src in (label, disp):
        for run in DEVA_RUN_RE.findall(src or ""):
            stems += [run, _stem(run)]
    for c in dict.fromkeys(stems):
        sp = _find_span(out, c, prefix=True)
        if sp:
            return sp
    return None


def relink(core: str, kind: str, translate: TranslateFn, slots: dict[int, Slot], notes: Notes) -> str:
    """Last resort when the model loses tags twice: translate the sentence as
    plain text (keeps it whole), then put each link back around its
    translated text. Links that can't be placed get a reviewer comment;
    placeholders (citations, templates) go at the end of the sentence."""
    plain = _plain(core)
    out = translate(plain, kind) if is_translatable(plain) else plain
    placed: set[str] = set()
    for m in G_LEAF_RE.finditer(core):
        gid, disp = m.group(1), _plain(m.group(2))
        label = translate(disp, "label") if is_translatable(disp) else None
        sp = link_spans(out, disp, label)
        if sp:
            i, j = sp
            out = out[:i] + f'<g id="{gid}">' + out[i:j] + "</g>" + out[j:]
            placed.add(gid)
    # Pairs not placed (no match, or nested ones): formatting is simply dropped,
    # a link gets a comment the reviewer sees in the editor.
    for m in G_ONE_RE.finditer(core):
        gid = m.group(1)
        slot = slots.get(int(gid))
        if gid not in placed and slot and slot.kind in ("link", "xlink"):
            close = core.find("</g>", m.end())
            disp = _plain(core[m.end():close]) if close >= 0 else ""
            out += notes.add(f'MT: link to {slot.target} ("{disp}") was lost in translation; please re-add')
    tail = "".join(f'<x id="{x}"/>' for x in X_ONE_RE.findall(core))
    return out + tail


def translate_piece(core: str, kind: str, translate: TranslateFn, slots: dict[int, Slot],
                    notes: Notes) -> tuple[str, str]:
    """→ (translated core with tags, how) where how is "ok" or "fallback"."""
    if not ANY_TAG_RE.search(core):
        return translate(core, kind), "ok"
    mk = to_marks(core)
    if mk:
        back = from_marks(translate(mk.text, kind), mk)
        if back is not None and tags_match(core, back):
            return back, "ok"
    elif kind == "sentence" and core.count("<g id=") > len(MARKS):
        # Too many links for the marks form: a paragraph is translated sentence by
        # sentence instead (each sentence stays whole), so most of them can use it.
        sents = split_sentences(core)
        if len(sents) > 1:
            outs = [(s, translate_piece(s, kind, translate, slots, notes)) for s in sents]
            text = " ".join(o for _, (o, _) in outs)
            return text, "ok" if all(h == "ok" for _, (_, h) in outs) else "fallback"
    out = normalize_tags(translate(core, "tagged"))
    if tags_match(core, out):
        return out, "ok"
    return relink(core, kind, translate, slots, notes), "fallback"


def translate_label(text: str, translate: TranslateFn) -> str:
    """A title such as "Ayu (आयुः)": only the English part is translated."""
    mixed = split_mixed(text, "heading")
    if mixed:
        return "".join(translate(p.text, p.kind) if p.translate else p.text for p in mixed)
    return translate(text, "heading") if is_translatable(text) else text


# ---------------------------------------------------------------------------
# High-level: translate a page
# ---------------------------------------------------------------------------
@dataclass
class PageStats:
    segments: int = 0        # pieces with text
    translated: int = 0      # sent to the model, markup intact
    fallback: int = 0        # markup lost twice; sentence relinked
    skipped: int = 0         # verse / Devanagari / no letters
    notes: int = 0           # reviewer comments added for links that could not be placed


def translate_wikitext(
    wikitext: str,
    translate: TranslateFn,
    link_map_fn: Optional[Callable[[list[str]], dict[str, str]]] = None,
    map_fn: Callable = map,
    max_chars: int = 1800,
) -> tuple[str, PageStats]:
    """Translate a wikitext page. map_fn can be a ThreadPoolExecutor.map for concurrency."""
    masked = Masker().mask(wikitext)
    lines = [segment_line(l, masked.slots, max_chars) for l in masked.text.split("\n")]
    jobs = [p for line in lines for p in line if p.translate]
    notes = Notes(masked.slots)
    stats = PageStats()

    def work(p: Piece) -> tuple[str, str]:
        return translate_piece(p.text, p.kind, translate, masked.slots, notes)

    results = dict(zip(map(id, jobs), map_fn(work, jobs)))
    new_lines = []
    for line in lines:
        out = []
        for p in line:
            if p.translate:
                text, how = results[id(p)]
                stats.segments += 1
                if how == "ok":
                    stats.translated += 1
                else:
                    stats.fallback += 1
                out.append(text)
            else:
                if LETTER_RE.search(visible_text(p.text)):
                    stats.segments += 1
                    stats.skipped += 1
                out.append(p.text)
        new_lines.append("".join(out))
    stats.notes = notes.count

    link_map = link_map_fn(masked.link_targets()) if link_map_fn else {}
    return unmask("\n".join(new_lines), masked.slots, link_map), stats
