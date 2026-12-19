# Dharmawiki × BharatGen Param — translation bot

Machine-translates Dharmawiki articles with the **Param** model (`param-translate`). Every translation is saved as an **unpublished draft inside the wiki**. Editors review and fix drafts in the **same editor they already use** (VisualEditor or source). They publish by changing one word.

## What the site is running (checked 2026-11-19)

Facts taken from `api.php?action=query&meta=siteinfo`:

| Item | Value | Why it matters |
|---|---|---|
| Platform | **MediaWiki 1.35.4** | The standard Action API is used for read, edit, move and setpagelanguage |
| Editors | VisualEditor plus the source editor | Drafts live inside the wiki, so no new editor is needed |
| Translate / ContentTranslation extensions | **not installed** | We use an external bot instead (see "Why this approach") |
| Extension:Moderation | **installed** | The bot must be in `automoderated`, or every draft gets stuck in Special:Moderation |
| ParserFunctions, Scribunto | installed | Used by the banner and language-switcher templates |
| Content | ~760 articles; Sanskrit verses in `<blockquote>`, IAST lines, `<ref>`, `{{NeedCitation}}` and other templates | The masker keeps all of these byte-for-byte |

## How it works

```
 English page ──fetch (API)──► mask markup ──► Param API ──► unmask/validate
      │                                                         │
      │                                     Translation:<Title>/hi  (draft, noindex)
      │                                     {{Machine translation|status=needs-review}}
      │                                                         │  editors fix text in the normal editor,
      │                                                         │  then set status=reviewed
      │                                       `publish` ──────► <Title>/hi  (public)
      │                                                          {{Translated page}}
      └─ source edited later ─► bot re-translates bot-only drafts; human-edited
                                drafts and published pages are only FLAGGED (outdated=…) with a diff link
```

**What gets translated.** Prose, headings, list items, table cells and the display text of links (`[[Ayurveda|…]]` keeps its target). A link is pointed at the `/hi` page once that page exists.

**What is never sent to the model.** Templates, `<ref>…</ref>`, `<references/>`, comments, categories, files, magic words, HTML tag markup, and Devanagari or IAST verse lines (detected by script).

**Safety checks.**
- Markup is replaced with XLIFF-style tags (`<x id="3"/>`, `<g id="5">text</g>`); bold/italic/`<span>` become `<g>` pairs, so they move with their words.
- Each line is cut into pieces at table-cell separators, `<br>`, block tags (`<blockquote>` …) and citations that follow a full stop, so the model rarely sees a placeholder at all.
- Mixed headings such as `परिचयः ॥ Introduction` keep the Sanskrit part as it is; only the English part is translated (`परिचयः ॥ परिचय`). Article titles work the same way.
- A piece whose only markup is up to four links / formatting pairs is sent as plain text with the links marked `[ ] { } « » ⟨ ⟩` (the form the Param checkpoint keeps reliably, see `web_translate/`). Anything else uses the XLIFF tags and `tag_prompt`.
- After each reply, the bot checks that every mark / tag came back. If not, it tries the XLIFF form; if that fails too, it translates the **whole sentence** as plain text and puts each link back around its translated words. A link it can't place gets an HTML comment (`<!-- MT: link to … was lost in translation; please re-add -->`) that reviewers see in the editor. Sentences are never cut into separately translated fragments.
- A paragraph with more links than there are marks is translated sentence by sentence (each sentence whole), so the marks form still works for most of it.
- When links are put back after a plain translation, the matcher also finds inflected and parenthesised forms: "Bala (बलम्)" → "बल (बलम्)", "Prakruti (प्रकृतिः)" → "प्रकृति", "doshas" → "दोषों". On 12 Dharmawiki articles (242 links) every link came back and no reviewer comment was needed.
- **Glossary** (`glossary.yaml`, `param.glossary`): fixed spellings per language. `source` entries replace an English name before translation (Sharngadhara → शार्ङ्गधर); `target` entries correct a wrong spelling in the reply (शरंगधर → शार्ङ्गधर). Reviewers can add entries as they find repeated mistakes.
- Tests confirm that masking and unmasking with no translation in between returns the page byte-for-byte.

**Speed.** Requests are sent the way `web_translate/` sends them: thinking switched off (`extra_body.chat_template_kwargs.enable_thinking: false`), `max_tokens` capped at ~3× the input so a looping reply stops quickly, the checkpoint's own prompt. An empty, cut-off or looping reply is retried once with a repetition penalty; if it still fails, the English is kept for the reviewer and not cached. Each page logs its piece count, fallbacks and time; the run ends with a summary.

**Parallel pages + background saving.** Up to `pages.parallel` (4) pages are translated at once, all sharing one pool of `param.concurrency` (64) model requests in flight. vLLM batches them, as with web_translate. A finished page goes to a single background saver thread that writes it to the wiki, so translation never waits on saving. Wiki edits still happen one at a time, with `edit_delay` between them. An overload guard halves the requests in flight when the server answers 429/5xx or times out, then raises the cap again as calls succeed. Every request is independent and uses temperature 0, so the drafts are identical to translating one page at a time (checked by `tests/test_parallel.py`). The translation memory uses SQLite WAL mode, so dozens of threads writing to it don't queue behind disk flushes.

Measured on 20 random Dharmawiki articles against a local fake Param server (latency grows with text length; thinking not simulated): original code **24.5 s**, one page at a time **8.5 s**, four pages with background saving **3.2 s**. The drafts were identical. Real speed depends on the Param server.

**Translation memory.** Every paragraph translation is cached in SQLite. When an article changes, only the changed paragraphs are sent to Param again.

**Lost state file.** If `state.sqlite` is missing (fresh container, S3 copy lost), a draft whose banner already has the current source `revid` is recognised as up to date instead of being translated again.

**Never overwrites people.** A draft that a human has edited is never replaced. Published pages are never replaced either. When the source changes, the bot adds `outdated=<rev>` to the banner instead. That puts the page in `Category:Outdated translations (hi)` with a "see what changed" diff link.

## Why this approach (vs. alternatives)

| Option | Verdict |
|---|---|
| **External bot + draft namespace (this repo)** | Requires no new extension and no change to how editors work. Uses only APIs that ship with MediaWiki 1.35. Easy to add languages. |
| Extension:Translate + a custom Param MT backend | Every source page must be wrapped in `<translate>` tags. Editors would work in Special:Translate's segment editor (a different editor). It's heavy to upgrade on 1.35. Only worth it if you want sentence-level translation sync long-term. |
| Separate wiki per language (hi.dharmawiki.org) | Clean URLs, but you'd run a second wiki on AWS. You can still migrate to it later, because the bot only needs the `published` title pattern changed. |
| Using Moderation as the review gate | Editors can only approve or reject there, not comfortably edit first. A draft namespace is better for "machine translation, then human editing". |

## One-time wiki setup (an admin, ~15 minutes)

1. Append `wiki/LocalSettings.translation.php` to `LocalSettings.php` on the AWS server. It adds the `Translation:` namespace (id 3000, noindex, VisualEditor enabled), main-namespace subpages, and page-language support.
2. Create these pages and paste in the matching files from `wiki/`:
   - `Template:Machine translation`
   - `Template:Translated page`
   - `Template:Languages`
3. Create a user, e.g. **ParamTranslator**. Add it to the groups **bot** and **automoderated** (Special:UserRights).
4. Create a bot password at **Special:BotPasswords** (e.g. name `param`). Grant: high-volume editing, edit existing pages, create/edit/move pages, change page language. The login becomes `ParamTranslator@param`.
5. Optionally, add `{{Languages}}` to articles (or to a common template) so readers can switch languages.

## Run it

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml
export MANCH_API_KEY=...  WIKI_BOT_USER='ParamTranslator@param'  WIKI_BOT_PASSWORD=...

python -m dwtranslate try --lang hi "Ayu is the Samskrit term which refers to Life."   # check key + prompt
python -m dwtranslate translate --lang hi --page "Ayu (आयुः)" --dry-run             # writes ./output/hi/*.wikitext only
python -m dwtranslate translate --lang hi --category "Category:Ayurveda" --limit 10   # real drafts in Translation:
python -m dwtranslate translate --lang hi --all                                       # everything (safe to re-run)
python -m dwtranslate publish   --lang hi --dry-run                                   # show what would go live
python -m dwtranslate publish   --lang hi
python -m dwtranslate status
```

**Suggested rollout.**
1. Do dry runs on 5–10 varied pages and have an editor judge the quality.
2. Tune `param.prompt` / `tag_prompt` if needed.
3. Do one category for real.
4. Then run `--all`.

**Adding a language** means one line under `languages:` (e.g. `mr: Marathi`), then `translate --lang mr --all`.

**Editor workflow.**
1. Open `Category:Machine translations needing review (hi)` and pick a page.
2. Edit it in the usual editor.
3. When done, change `status=needs-review` to `status=reviewed` in the banner.
4. The next `publish` run moves the page to `Title/hi` with its history kept, and swaps in the "Translated page" note.

## Deploy on AWS

The bot is a short batch job, so it doesn't need a server running all the time.

1. **Build and push the image.** `docker build -t dwtranslate . && docker push <account>.dkr.ecr.<region>.amazonaws.com/dwtranslate`
2. **Store secrets.** Put `MANCH_API_KEY`, `WIKI_BOT_USER` and `WIKI_BOT_PASSWORD` in **Secrets Manager**. Inject them into the ECS task definition as `secrets`.
3. **Persist state.** Create an S3 bucket and set the env var `STATE_S3_URI=s3://<bucket>/state.sqlite`. The task downloads the state at start and uploads it at the end. Give the task role `s3:GetObject`/`PutObject` on that key.
4. **Schedule it.** Create two **EventBridge Scheduler → ECS RunTask (Fargate)** schedules:
   - nightly: command `["translate","--lang","hi","--all"]`, which picks up new and changed pages
   - hourly or nightly: command `["publish","--lang","hi"]`
   - Don't run two tasks at once, because they share one SQLite state file.
5. **Network.** The task needs outbound HTTPS to `dharmawiki.org` and `llm-dev-mancha.bharatgen.dev`. If the wiki runs in the same VPC, you can point `wiki.api_url` at the internal hostname.

A first full run is 924 pages (checked 2026-12-18) and about 2.1 million English words per language. With parallel pages it is mostly bounded by the Param server's throughput and by `edit_delay` (one save at a time). Later runs only send changed paragraphs.

## Layout

```
dwtranslate/wikitext.py   masking, segmentation, verse detection, validation, unmasking
dwtranslate/llm.py        Param client: retries, translation-memory cache, long-paragraph chunking
dwtranslate/mediawiki.py  Action API client: bot-password login, edit, move, setpagelanguage
dwtranslate/pipeline.py   draft / refresh / outdated / publish logic
dwtranslate/store.py      SQLite state (+ S3 sync)
wiki/                     LocalSettings snippet + the three templates
tests/                    `pytest` — round-trip + full flow against a fake wiki
```

## Limitations to know about

- **`Main Page` is excluded.** It's widgets and layout, so it's best translated by hand once.
- **Navigation/sidebar.** The interface (`MediaWiki:Sidebar`, system messages) follows the user's language via UniversalLanguageSelector. Translate those messages by hand in `MediaWiki:Sidebar/hi` etc.
- **Check against the real model.** The prompts and link marks follow `web_translate/`, which was evaluated on the Param checkpoint, but this wikitext flow hasn't been measured end-to-end yet. The `fallback` and `notes` counts in `status`/stats show how often markup is lost. If your endpoint ignores `enable_thinking`, the log says so once (and requests stay slow).
