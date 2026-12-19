"""Links kept through the fallback, the glossary, and a lost state file."""
import re

from dwtranslate.glossary import Glossary
from dwtranslate.llm import ParamTranslator
from dwtranslate.pipeline import Pipeline
from dwtranslate.store import Store
from dwtranslate.wikitext import Masker, Notes, link_spans, relink, translate_wikitext, unmask

from tests.test_pipeline import CFG, SAMPLE, FakeWiki, upper


# ---------------------------------------------------------------- link_spans
def test_link_found_with_changed_ending():
    out = "इस प्रकार प्रकृति और विकृति की जांच आवश्यक है।"
    i, j = link_spans(out, "Prakruti (प्रकृतिः)", None)
    assert out[i:j] == "प्रकृति"


def test_link_found_by_parenthesised_devanagari():
    out = "दोष (दूष्यम्), देश (देशम्), बल (बलम्), काल (कालम्) आदि।"
    i, j = link_spans(out, "Bala (बलम्)", None)
    assert out[i:j] == "बल (बलम्)"


def test_link_wraps_whole_inflected_word():
    out = "रोगों की चिकित्सा के लिए दोषों का संतुलन।"
    i, j = link_spans(out, "doshas", "दोष")
    assert out[i:j] == "दोषों"


def test_link_not_placed_inside_another_word():
    out = "कमल का फूल।"
    assert link_spans(out, "malas", "मल") is None


def test_link_skips_already_linked_text():
    out = '<g id="1">दोष</g> और दोष।'
    i, j = link_spans(out, "dosha", "दोष")
    assert i > out.index("</g>")


def test_relink_keeps_links_the_old_matcher_lost():
    src = ("The factors are [[Balam (बलम्)|Bala (बलम्)]], [[Prakrti (प्रकृतिः)|Prakruti (प्रकृतिः)]] "
           "and [[Doshas (दोषाः)|doshas]].")
    m = Masker().mask(src)
    hindi = "कारक बल (बलम्), प्रकृति (प्रकृति) और दोषों हैं।"

    def tr(s, kind="sentence"):
        return {"doshas": "दोष"}.get(s, hindi)

    out = unmask(relink(m.text, "sentence", tr, m.slots, Notes(m.slots)), m.slots)
    assert "[[Balam (बलम्)|बल (बलम्)]]" in out
    assert "[[Prakrti (प्रकृतिः)|प्रकृति (प्रकृति)]]" in out
    assert "[[Doshas (दोषाः)|दोषों]]" in out
    assert "MT: link" not in out


def test_many_links_go_sentence_by_sentence():
    links = " ".join(f"[[T{i}|w{i}]]" for i in range(6))
    src = f"First {links} here. Second sentence [[A|b]] too."
    calls = []

    def tr(s, kind="sentence"):
        calls.append(s)
        return s.upper()

    body, stats = translate_wikitext(src, tr)
    assert body.count("[[") == 7 and "MT: link" not in body
    assert stats.fallback == 0
    assert any(c.startswith("Second") for c in calls)      # split, not sent as one paragraph


# ------------------------------------------------------------------ glossary
def test_glossary_prepare_and_fix():
    g = Glossary({"Sharngadhara": "शार्ङ्गधर", "10 fold examination": "दशविध परीक्षा"},
                 {"वागभट": "वाग्भट", "सारा परीक्षा": "सार परीक्षा"})
    assert g.prepare("Acharya SHARNGADHARA wrote") == "Acharya शार्ङ्गधर wrote"
    assert g.prepare("the 10 fold examination.") == "the दशविध परीक्षा."
    assert g.prepare("Sharngadharas") == "Sharngadharas"           # whole words only
    assert g.fix("वागभट ने कहा") == "वाग्भट ने कहा"
    assert g.fix("वागभट्ट") == "वागभट्ट"                            # not inside a longer word
    assert g.fix("सारा परीक्षा।") == "सार परीक्षा।"


def test_translator_applies_glossary(tmp_path):
    gpath = tmp_path / "g.yaml"
    gpath.write_text("hi:\n  source:\n    Vagbhata: वाग्भट\n  target:\n    शरंगधर: शार्ङ्गधर\n",
                     encoding="utf-8")
    t = ParamTranslator({"base_url": "http://m/v1", "api_key": "k", "glossary": str(gpath)},
                        Store(str(tmp_path / "s.sqlite")), "hi", "Hindi")
    seen = []

    def fake(text, kind):
        seen.append(text)
        return "शरंगधर और " + text

    t._translate_uncached = fake
    out = t.translate("Vagbhata and others")
    assert seen == ["वाग्भट and others"]
    assert out.startswith("शार्ङ्गधर और ")


# -------------------------------------------------------- lost state file
def test_lost_state_file_does_not_retranslate(tmp_path):
    wiki = FakeWiki()
    wiki._put("Ayu", SAMPLE, "Editor1")
    p1 = Pipeline(CFG, wiki, Store(str(tmp_path / "a.sqlite")), "hi")
    p1.tr.translate = upper
    assert p1.translate_page("Ayu") == "draft-saved"
    n = len(wiki.pages["Translation:Ayu/hi"])

    calls = []
    p2 = Pipeline(CFG, wiki, Store(str(tmp_path / "fresh.sqlite")), "hi")   # state lost
    p2.tr.translate = lambda s, kind="sentence": calls.append(s) or upper(s)
    assert p2.translate_page("Ayu") == "up-to-date"
    assert calls == []
    assert len(wiki.pages["Translation:Ayu/hi"]) == n                    # no new revision


def test_danda_ends_a_word():
    out = "यह दोष। और भी"
    i, j = link_spans(out, "dosha", "दोष")
    assert out[i:j] == "दोष"


def test_paren_link_does_not_grab_an_unrelated_word():
    out = "व्यक्ति की अग्नि की शक्ति (अग्निः) निर्धारित करने के लिए।"
    i, j = link_spans(out, "Agni (अग्निः)", None)
    assert out[i:j] == "अग्निः"
