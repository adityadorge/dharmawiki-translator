"""Orchestration: source page -> machine-translated draft -> (editor review) -> published page."""
from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Iterable, Optional, Union

import mwparserfromhell as mwp

from .llm import ParamTranslator
from .mediawiki import MediaWiki
from .store import Store
from .wikitext import DEVANAGARI_RE, LETTER_RE, normalize_title, translate_label, translate_wikitext

log = logging.getLogger(__name__)

DRAFT_TPL = "Machine translation"
PUBLISHED_TPL = "Translated page"
REVIEWED = {"reviewed", "approved", "publish", "ready"}


class Pipeline:
    def __init__(self, cfg: dict, wiki: MediaWiki, store: Store, lang: str):
        self.cfg, self.wiki, self.store, self.lang = cfg, wiki, store, lang
        self.lang_name = cfg["languages"][lang]
        self.tr = ParamTranslator(cfg["param"], store, lang, self.lang_name)
        # One shared pool of model requests for every page in flight (the limiter
        # in ParamTranslator caps what actually reaches the server).
        self.pool = ThreadPoolExecutor(max_workers=self.tr.concurrency, thread_name_prefix="param")
        # Pages translated at the same time, so the model never idles between pages.
        self.parallel_pages = max(1, int(cfg["pages"].get("parallel", 4)))
        # Background saver: every wiki write goes through this single thread, so
        # translation never waits on saving, and edits stay one at a time
        # (MediaWiki.edit still sleeps edit_delay after each).
        self.saver = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wiki-save")
        t = cfg["titles"]
        self.draft_fmt, self.pub_fmt = t["draft"], t["published"]
        self.draft_ns = t.get("draft_namespace", 3000)
        self.lang_suffixes = tuple(f"/{c}" for c in cfg["languages"])

    def draft_title(self, src: str) -> str:
        return self.draft_fmt.format(title=src, lang=self.lang)

    def pub_title(self, src: str) -> str:
        return self.pub_fmt.format(title=src, lang=self.lang)

    # ------------------------------------------------------------------ select
    def select(self, pages=None, category=None, all_pages=False, limit=None) -> list[str]:
        titles: list[str] = list(pages or [])
        if category:
            titles += list(self.wiki.category_members(category))
        if all_pages:
            for ns in self.cfg["pages"].get("namespaces", [0]):
                titles += list(self.wiki.all_pages(ns))
        excl = set(self.cfg["pages"].get("exclude_titles", []))
        out, seen = [], set()
        for t in titles:
            if t in seen or t in excl or t.endswith(self.lang_suffixes):
                continue
            seen.add(t)
            out.append(t)
        return out[:limit] if limit else out

    # --------------------------------------------------------------- translate
    def translate_pages(self, titles: Iterable[str], dry_run=False, force=False, out_dir="output"):
        """Translate up to `pages.parallel` pages at once; finished pages are
        handed to the background saver while the next ones are translated."""
        titles = list(titles)
        t0, calls0 = time.time(), self.tr.calls
        pending: dict[str, Union[str, Future]] = {}
        with ThreadPoolExecutor(max_workers=self.parallel_pages, thread_name_prefix="page") as pages:
            futs = {pages.submit(self._safe_translate, t, dry_run, force, out_dir): t for t in titles}
            for i, f in enumerate(as_completed(futs), 1):
                t = futs[f]
                pending[t] = f.result()
                state = "queued for saving" if isinstance(pending[t], Future) else pending[t]
                log.info("[%d/%d] %s -> %s", i, len(titles), t, state)
        results = {t: self._resolve(t, pending[t]) for t in titles}
        dt = time.time() - t0
        log.info("done: %d pages in %.0fs (%.1fs/page), %d Param calls, %d segments left in English, "
                 "requests in flight now capped at %d", len(titles), dt, dt / max(1, len(titles)),
                 self.tr.calls - calls0, self.tr.failures, self.tr.limiter.limit)
        return results

    def translate_page(self, title: str, dry_run=False, force=False, out_dir="output") -> str:
        """One page, waiting for its save to finish."""
        return self._resolve(title, self._translate_page(title, dry_run, force, out_dir))

    def _safe_translate(self, title, dry_run, force, out_dir):
        try:
            return self._translate_page(title, dry_run=dry_run, force=force, out_dir=out_dir)
        except Exception as e:  # keep going; record the failure
            log.exception("failed: %s", title)
            self.store.page_put(title, self.lang, state="error", stats=str(e)[:500])
            return "error"

    def _resolve(self, title: str, r: Union[str, Future]) -> str:
        if not isinstance(r, Future):
            return r
        try:
            return r.result()
        except Exception as e:
            log.exception("saving failed: %s", title)
            self.store.page_put(title, self.lang, state="error", stats=str(e)[:500])
            return "error"

    def _save(self, fn, *args) -> Future:
        """Run a wiki write on the background saver thread."""
        return self.saver.submit(fn, *args)

    def _translate_page(self, title: str, dry_run=False, force=False, out_dir="output") -> Union[str, Future]:
        """→ a status, or a Future for the status when a wiki write was queued."""
        src = self.wiki.page(title)
        if not src or src["redirect"]:
            return "missing-or-redirect"
        title = src["title"]
        if set(src["categories"]) & set(self.cfg["pages"].get("exclude_categories", [])):
            return "excluded-category"
        if not self._is_source_language(src["content"]):
            return "excluded-not-english"

        rec = self.store.page_get(title, self.lang) or {}
        draft_t, pub_t = self.draft_title(title), self.pub_title(title)
        existing = self.wiki.exists([draft_t, pub_t])

        if not force and pub_t in existing:
            if rec.get("source_revid") == src["revid"] or self._tpl_revid(pub_t, PUBLISHED_TPL) == src["revid"]:
                return "up-to-date"
            self.store.page_put(title, self.lang, state="published-outdated")
            if not dry_run:
                return self._save(self._mark_outdated_job, pub_t, PUBLISHED_TPL, src["revid"], "published-outdated")
            return "published-outdated"

        if not force and draft_t in existing:
            if rec.get("source_revid") == src["revid"]:
                return "up-to-date"
            if rec.get("source_revid") is None and self._tpl_revid(draft_t, DRAFT_TPL) == src["revid"]:
                # state file lost or new (fresh container, S3 copy missing): the
                # draft's banner says it is already from this revision
                self.store.page_put(title, self.lang, source_revid=src["revid"], target_title=draft_t,
                                    state="draft")
                return "up-to-date"
            humans = self.wiki.editors(draft_t) - {self.wiki.username}
            if humans:  # never overwrite editors' work
                self.store.page_put(title, self.lang, state="draft-outdated")
                if not dry_run:
                    return self._save(self._mark_outdated_job, draft_t, DRAFT_TPL, src["revid"], "draft-outdated")
                return "draft-outdated"

        t0 = time.time()
        title_job = self.pool.submit(translate_label, title, self.tr.translate)
        body, stats = translate_wikitext(src["content"], self.tr.translate,
                                         link_map_fn=self._published_link_map, map_fn=self.pool.map,
                                         max_chars=self.tr.max_chars)
        local_title = title_job.result()
        log.info("%s: %d pieces (%d fallback, %d link notes, %d skipped) translated in %.1fs",
                 title, stats.segments, stats.fallback, stats.notes, stats.skipped, time.time() - t0)
        header = ("{{%s|source=%s|lang=%s|revid=%d|title=%s|status=needs-review}}\n"
                  % (DRAFT_TPL, title, self.lang, src["revid"], local_title.replace("|", "{{!}}")))
        content = header + body
        stats_s = json.dumps(stats.__dict__)

        if dry_run:
            p = Path(out_dir) / self.lang / (re.sub(r'[\\/:*?"<>|]', "_", title) + ".wikitext")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            self.store.page_put(title, self.lang, state="dry-run", stats=stats_s)
            return f"dry-run -> {p}"

        return self._save(self._save_draft_job, title, draft_t, content, src["revid"], stats_s)

    def _save_draft_job(self, title, draft_t, content, revid, stats_s) -> str:
        r = self.wiki.edit(draft_t, content,
                           summary=f"Machine translation ({self.lang_name}) of [[{title}]] rev {revid} via BharatGen Param — needs review")
        if self.cfg.get("set_page_language"):
            self.wiki.set_page_language(draft_t, self.lang, "Machine translation")
        self.store.page_put(title, self.lang, source_revid=revid, target_title=draft_t,
                            target_revid=r.get("newrevid"), state="draft" if r.get("result") == "Success" else "queued",
                            stats=stats_s)
        log.info("saved %s", draft_t)
        return "draft-saved" if r.get("result") == "Success" else "queued-by-moderation"

    def _mark_outdated_job(self, title, tpl_name, revid, status) -> str:
        self._mark_outdated(title, tpl_name, revid)
        return status

    # ----------------------------------------------------------------- publish
    def publish(self, dry_run=False) -> dict:
        """Move drafts whose template has status=reviewed to the public title."""
        results = {}
        suffix = f"/{self.lang}"
        for t in self.wiki.all_pages(self.draft_ns):
            if not t.endswith(suffix):
                continue
            page = self.wiki.page(t)
            code = mwp.parse(page["content"])
            tpl = next((x for x in code.filter_templates() if normalize_title(str(x.name)) == DRAFT_TPL), None)
            if not tpl or self._param(tpl, "status").lower() not in REVIEWED:
                continue
            source, revid = self._param(tpl, "source"), self._param(tpl, "revid")
            pub_t = self.pub_title(source)
            new_tpl = "{{%s|source=%s|lang=%s|revid=%s|title=%s}}" % (
                PUBLISHED_TPL, source, self.lang, revid, self._param(tpl, "title"))
            code.replace(tpl, new_tpl)
            text = self._relink(str(code))
            if dry_run:
                results[t] = f"would publish -> {pub_t}"
                continue
            if self.wiki.exists([pub_t]):
                results[t] = f"skipped: {pub_t} already exists (merge manually)"
                continue
            self.wiki.move(t, pub_t, reason=f"Publishing reviewed {self.lang_name} translation of [[{source}]]")
            self.wiki.edit(pub_t, text, summary="Published reviewed translation", nocreate=True)
            if self.cfg.get("set_page_language"):
                self.wiki.set_page_language(pub_t, self.lang, "Translated page")
            self.store.page_put(source, self.lang, target_title=pub_t, state="published",
                                source_revid=int(revid) if revid.isdigit() else None)
            results[t] = f"published -> {pub_t}"
        return results

    # ----------------------------------------------------------------- helpers
    def _is_source_language(self, text: str) -> bool:
        letters = LETTER_RE.findall(text)
        return bool(letters) and len(DEVANAGARI_RE.findall(text)) / len(letters) < 0.6

    def _published_link_map(self, targets: list[str]) -> dict[str, str]:
        norm = {normalize_title(t.split("#")[0]) for t in targets if t.strip()}
        cand = {self.pub_title(t): t for t in norm}
        found = self.wiki.exists(list(cand))
        return {cand[p]: p for p in found}

    def _relink(self, text: str) -> str:
        code = mwp.parse(text)
        links = [l for l in code.filter_wikilinks() if ":" not in str(l.title).lstrip(":")]
        m = self._published_link_map([str(l.title) for l in links])
        for l in links:
            base = normalize_title(str(l.title).split("#")[0])
            if base in m:
                if l.text is None:
                    l.text = str(l.title)
                l.title = m[base] + ("#" + str(l.title).split("#", 1)[1] if "#" in str(l.title) else "")
        return str(code)

    @staticmethod
    def _param(tpl, name: str) -> str:
        return str(tpl.get(name).value).strip() if tpl.has(name) else ""

    def _tpl_revid(self, title: str, tpl_name: str) -> Optional[int]:
        p = self.wiki.page(title)
        if not p:
            return None
        for x in mwp.parse(p["content"]).filter_templates():
            if normalize_title(str(x.name)) == tpl_name and x.has("revid"):
                v = str(x.get("revid").value).strip()
                return int(v) if v.isdigit() else None
        return None

    def _mark_outdated(self, title: str, tpl_name: str, new_revid: int):
        p = self.wiki.page(title)
        code = mwp.parse(p["content"])
        for x in code.filter_templates():
            if normalize_title(str(x.name)) == tpl_name:
                if x.has("outdated") and str(x.get("outdated").value).strip() == str(new_revid):
                    return
                x.add("outdated", str(new_revid))
                self.wiki.edit(title, str(code), basetimestamp=p["timestamp"],
                               summary=f"Source page changed (rev {new_revid}); flagging translation for update")
                return
        log.warning("%s has no {{%s}} template; not flagged", title, tpl_name)
