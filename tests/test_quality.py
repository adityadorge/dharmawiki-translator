"""Segmentation / tag-safety / request-shape checks added for speed + quality."""
import re

import pytest

from dwtranslate.llm import ParamTranslator
from dwtranslate.store import Store
from dwtranslate.wikitext import (
    Masker, from_marks, segment_line, split_mixed, to_marks, translate_label, translate_wikitext, unmask,
)

TRICKY = """'''[[Ayu]]''' is ''very'' <span style="color:red">old</span>.<ref>a</ref> More [[A|b ''c'']] text.
== परिचयः ॥ Introduction ==
=== इतिहासः ॥ History ===
== Introduction (परिचयः) ==
{| class="wikitable"
! Type !! Description
|-
| Hitayu || A life that is good<br>for society
|}
* '''Bold''' item with [https://x.org link] and {{T|a}} mid.
<blockquote>''Meaning:'' The union is Ayu.</blockquote>
'''unclosed bold"""


def upper(s, kind="sentence"):
    return re.sub(r"(<[^>]+>)|([^<]+)", lambda m: m.group(1) or m.group(2).upper(), s)


def recorder(fn=upper):
    calls = []

    def tr(s, kind="sentence"):
        calls.append((kind, s))
        return fn(s, kind)
    return tr, calls


def test_roundtrip_tricky():
    m = Masker().mask(TRICKY)
    assert unmask(m.text, m.slots) == TRICKY
    out, _ = translate_wikitext(TRICKY, lambda s, k=None: s)
    assert out == TRICKY


def test_bilingual_headings_translate_english_keep_sanskrit():
    tr, calls = recorder()
    out, _ = translate_wikitext(TRICKY, tr)
    assert "== परिचयः ॥ INTRODUCTION ==" in out
    assert "=== इतिहासः ॥ HISTORY ===" in out          # used to be skipped: >50% Devanagari
    assert "== INTRODUCTION (परिचयः) ==" in out
    # the Sanskrit part never goes to the model
    assert not any("परिचयः" in s or "इतिहासः" in s for _, s in calls)
    assert ("heading", "History") in calls


def test_title_mixed():
    tr, calls = recorder()
    assert translate_label("Ayu (आयुः)", tr) == "AYU (आयुः)"
    assert calls == [("heading", "Ayu")]
    assert translate_label("आयुर्वेदः", tr) == "आयुर्वेदः"


def test_table_cells_and_br_are_separate_pieces():
    tr, calls = recorder()
    out, _ = translate_wikitext(TRICKY, tr)
    sent = [s for _, s in calls]
    assert "Type" in sent and "Description" in sent and "Hitayu" in sent
    assert "A life that is good" in sent and "for society" in sent
    assert not any("<x" in s for s in sent if "Type" in s or "society" in s)
    assert "! TYPE !! DESCRIPTION" in out and "| HITAYU || A LIFE THAT IS GOOD<br>FOR SOCIETY" in out


def test_sentence_end_citation_splits_and_links_use_marks():
    tr, calls = recorder()
    translate_wikitext("It is ''very'' old.<ref>a</ref> See [[Ayurveda]] now.", tr)
    assert calls == [("sentence", "It is [very] old."), ("sentence", "See [Ayurveda] now.")]


def test_bold_is_a_pair_not_a_stray_placeholder():
    segs = segment_line(Masker().mask("'''Ayu''' (Samskrit) is life.").text)
    core = next(p.text for p in segs if p.translate)
    assert core == '<g id="1">Ayu</g> (Samskrit) is life.'


def test_marks_roundtrip_and_validation():
    core = 'See <g id="3">Ayu</g> and <g id="5">Veda</g>.'
    mk = to_marks(core)
    assert mk.text == "See [Ayu] and {Veda}."
    assert from_marks("देखें [आयु] और {वेद}।", mk) == 'देखें <g id="3">आयु</g> और <g id="5">वेद</g>।'
    assert from_marks("देखें आयु और {वेद}।", mk) is None           # lost a mark
    assert from_marks("देखें [आयु {वेद]}।", mk) is None             # crossing
    assert to_marks("See [5] <g id=\"3\">Ayu</g>") is None           # text has its own brackets
    assert to_marks('<g id="1"><g id="2">x</g></g>') is None         # nested -> XLIFF tags


def test_tag_loss_keeps_sentence_whole_and_relinks():
    """Model drops every mark and tag: the sentence must still be translated
    as one piece (no fragments), the link put back where its text is found."""
    words = {"Ayurveda": "आयुर्वेद"}

    def lossy(s, kind="sentence"):
        s = re.sub(r"<[^>]+>|[{}«»⟨⟩]|\[(?=\w+\])|(?<=\w)\](?!\])", "", s.replace("[5]", "§"))
        s = s.replace("§", "[5]")
        for a, b in words.items():
            s = s.replace(a, b)
        return s.upper()

    tr, calls = recorder(lossy)
    out, st = translate_wikitext("The concept is central to [[Ayurveda]] and old.[5]", tr)
    assert st.fallback == 1 and st.notes == 0
    assert ("sentence", "The concept is central to Ayurveda and old.[5]") in calls
    assert out == "THE CONCEPT IS CENTRAL TO [[Ayurveda|आयुर्वेद]] AND OLD.[5]"


def test_unplaceable_link_gets_reviewer_note_and_refs_kept():
    def lossy(s, kind="sentence"):
        if kind == "label":
            return "ग्रंथ"                        # never appears in the sentence below
        return re.sub(r"<[^>]+>|[\[\]{}«»⟨⟩]", "", s).upper()

    out, st = translate_wikitext("Read [[Charaka Samhita|the text]] here{{Cn}} now.", lossy)
    assert st.fallback == 1 and st.notes == 1
    assert "{{Cn}}" in out
    assert "<!-- MT: link to Charaka Samhita (\"the text\") was lost in translation; please re-add -->" in out


def test_split_mixed_refuses_link_across_scripts():
    assert split_mixed('<g id="1">Charaka (चरक)</g>', "heading") is None


# ---------------------------------------------------------------- LLM client
class FakeResp:
    def __init__(self, status, data=None, text=""):
        self.status_code, self._data, self.text = status, data, text

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))


def reply(content, finish="stop"):
    return FakeResp(200, {"choices": [{"message": {"content": content}, "finish_reason": finish}]})


@pytest.fixture
def tr(tmp_path):
    t = ParamTranslator({"base_url": "http://m/v1", "api_key": "k"}, Store(str(tmp_path / "s.sqlite")), "hi", "Hindi")
    t.sent = []

    def post(url, json, headers, timeout):
        t.sent.append(json)
        return t.replies.pop(0)
    t.session.post = post
    return t


def test_request_disables_thinking_and_caps_tokens(tr):
    tr.replies = [reply("आयु जीवन है।")]
    assert tr.translate("Ayu is life.") == "आयु जीवन है।"
    body = tr.sent[0]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["max_tokens"] == 96 + 3 * len("Ayu is life.")
    assert body["temperature"] == 0.0
    assert body["messages"][0]["content"] == "Translate the following English sentence to Hindi:\nAyu is life."
    # cached: no second call
    assert tr.translate("Ayu is life.") == "आयु जीवन है।" and len(tr.sent) == 1


def test_heading_prompt_and_stop_dropped(tr):
    tr.replies = [reply("परिचय।")]
    assert tr.translate("Introduction", "heading") == "परिचय"
    assert tr.sent[0]["messages"][0]["content"].startswith("Translate the following English heading to Hindi:")


def test_looping_reply_retried_with_penalty(tr):
    tr.replies = [reply("आयु आयु आयु आयु", "length"), reply("आयु जीवन है।")]
    assert tr.translate("Ayu is life.") == "आयु जीवन है।"
    assert tr.sent[1]["repetition_penalty"] == 1.12 and tr.sent[1]["temperature"] == 0.4


def test_failure_keeps_source_uncached(tr):
    tr.replies = [reply(""), reply("", "length")]
    assert tr.translate("Ayu is life.") == "Ayu is life."
    assert tr.failures == 1
    tr.replies = [reply("आयु जीवन है।")]
    assert tr.translate("Ayu is life.") == "आयु जीवन है।"


def test_gateway_rejecting_extra_fields_falls_back(tr):
    tr.replies = [FakeResp(400, text="unknown field chat_template_kwargs"), reply("नमस्ते")]
    assert tr.translate("Hello there") == "नमस्ते"
    assert "chat_template_kwargs" in tr.sent[0] and "chat_template_kwargs" not in tr.sent[1]


def test_ignored_enable_thinking_gets_more_budget(tr):
    tr.replies = [reply("<think>long reasoning", "length"), reply("<think>x</think>नमस्ते")]
    assert tr.translate("Hello there") == "नमस्ते"
    assert tr.sent[1]["max_tokens"] == tr.sent[0]["max_tokens"] + 2048
