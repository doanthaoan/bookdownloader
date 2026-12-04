# Plan — Book Downloader

The living plan: refactor, fixes, and future features. Shipped history lives in `CHANGELOG.md` and git; the old v1.0/v1.1 checklists were removed from this file (see git history before 2026-10-18).

Rules for every item: keep the DB as the source of truth (AGENTS.md), make the smallest diff, add no new dependencies unless an item says so, and run the `ship` skill when done. Size: **S** < 30 min, **M** about 1–2 h, **L** half a day or more.

---

## Phase 0 — Cleanup (no behavior change)

- [x] **S** Delete `backend/app/services/translate.py`. It is a legacy script that runs at import, holds an old hardcoded `cf_clearance` cookie, and reads `D:\An\...\new_1.txt`.
- [x] **S** Delete the stray files: root `__pycache__/` (old `db_manager`/`truyen_taodanhsach` pyc), `backend/.claude/codediff.txt` (172 KB), and `DESIGN_OLD.md`, which describes the pre-web Excel/HTML toolkit.
- [x] **S** `requirements.txt`: **add `curl_cffi`** (see Phase 1 #1) and remove `python-dotenv`, which nothing imports.
- [x] **S** Remove dead backend code:
  - `extractor.py`: `update_book_html_template` (418–499), the large commented selector block (243–333), and the `__main__` input() demo.
  - `database.py`: `get_books_by_status`, `get_pending_chapters`, `get_books_by_tag`, `get_download_stats`, and the redundant `conn.row_factory = sqlite3.Row` lines (already set in `_get_connection`).
  - `text_cleaner.py`: `clean_with_all_rules`, `clean_custom_rules`. `utils.py`: `format_stt`. `login.py`: `_extract_cookies`, `_save_config`.
  - `downloader.py`: unused `re`/`signal` imports, `save_interval` (read but never used; remove it from the Settings UI too), and the `__main__` demo.
- [x] **S** Remove dead frontend code: the unused API wrappers `settingsApi.getCookies/updateCookie/updateLoginConfig`, `statsApi.daily`, and `translateApi.getBook`; `redownloadCount` plus the commented UI in `BookDetails.jsx`; the commented block and `console.log` in `Dashboard.jsx`; unused imports in `Extraction.jsx` and `Translate.jsx`.
- [x] **S** Move `backend/data/familytree.md` (a reading note) out of `backend/data/`, e.g. into a `notes/` folder.
- [x] **S** Bring `README.md` up to date: features list, venv setup, and links to AGENTS.md and PLAN.md.

## Phase 1 — Real bugs (ranked)

Backend:
1. [x] **S** **curl_cffi missing from the venv.** `Translator._request_api` falls back to plain `requests`, and that can't pass Cloudflare with `cf_clearance` (the cookie is bound to the TLS fingerprint). So the API method probably always fails and drops to slow Selenium. Fix: `pip install curl_cffi` and add it to requirements.
2. [x] **M** **Data loss on re-extract.** `POST /books/extract` with an existing title → `process_book_chapters` → `save_chapters_to_db` runs `DELETE FROM chapters`, which wipes every downloaded chapter's content and status. Fix: when the book exists, append only the new chapters (same logic as continue-extract; see Phase 2 `append_new_chapters`).
3. [x] **S** **Blocking endpoints freeze the server.** These `async def` endpoints run Selenium or network calls on the event loop: `books.refresh-info`, `books.updates/check`, `translate.check`, `translate.text`, `translate.refresh-cookies` (up to 60s), and `settings.auto-login`. While one runs, every other request, including progress polling, hangs. Fix: change `async def` to `def` in all `app/api/*.py`. Everything there is sync sqlite anyway, so FastAPI will run them in its threadpool.
4. [x] **S** **Title edit is silently ignored.** `PUT /books/{id}` reports `updated_fields: ['title']`, but `db.update_book_info` has no `title` in `allowed`. Clearing author/summary/status (`""` → `None`) is also dropped by the `v is not None` filter. Fix: add `title` (keep `seo_title_*` unchanged so file names stay stable), and let callers pass `None` explicitly (filter on key presence, not on value).
5. [x] **M** **Download registry can get stuck.** `TruyenWikiDownloader.__init__` opens Chrome before `register_download` is checked. Any exception after registering and before the trailing `unregister_download` leaves the book "active" forever, so it returns 409 until restart. Fix: register first, then `try/finally: unregister`. Also look the book up by **id**, not title (`download_book(book['title'])` → `book_id`).
6. [x] **S** **Translator allows double runs.** `register_task` doesn't refuse an existing task, and registration happens inside the new thread, so two quick clicks start two runs. An exception before `_translate_run` (e.g. a DB error) also leaves the task registered. Fix: register in the request thread and return False if one already exists, mirroring `register_download`; then `try/finally: unregister`.
7. [x] **S** **Inconsistent `book_path` resolution.** The downloader uses it relative to the CWD. The API and translator use it relative to `backend/` and read `TRUYENWIKI['book_path']` vs `db.get_setting('book_path')` inconsistently. Fix: one `config.book_dir() -> Path` (backend-relative, read from DB) used everywhere.
8. [x] **S** `logs.py` computes `LOGS_PATH` at import, before `load_truyenwiki_config()`, so the `logs_path` setting is ignored. Fix: use the `config.logs_dir()` helper.
9. [x] **S** **Double delay per chapter.** `process_chapter` sleeps `download_delay_min..max`, then the loop sleeps another hardcoded 2–4s, so the configured delay isn't what happens. Fix: keep only the configured one, or add the extra pause as an explicit setting.
10. [x] **S** `DELETE /books/{id}` and `continue-extract`/`update-full` don't check `is_download_active`. Return 409 like the download endpoints.

Frontend:
11. [x] **S** `TextCleaning.jsx:241`: the relative `download_url` resolves against the Vite origin and 404s. Prefix it with the API base.
12. [x] **S** `Settings.jsx`: there is a PUT on every keystroke (`handleSettingChange`), which lags inputs and can save stale values out of order. Fix: keep local state and save on blur (or with a Save button).
13. [x] **M** `BookDetails.jsx` polling has a stale `downloading` closure, so polling can run forever. Polling also doesn't start after redownload, update-full, or continue-extract. Each poll clobbers the Edit Info form; only corrections are guarded. Fix: stop on `!progress.active` and start polling from every action. This is mostly solved by the Phase 2 split.
14. [x] **S** `Translate.jsx:155`: a double Start leaks an interval. Clear the old interval before setting a new one.
15. [x] **S** `Statistics.jsx`: "today" uses `toISOString()` (UTC), so it's off by a day before 07:00 local. Refresh also doesn't reload the log table.
16. [x] **S** `BookList.jsx`: search fires two fetches (stale `page` plus `setPage(1)`). The author filter fetches on every keystroke. The status filter is missing `ready_for_download`/`paused`. Tag links `/?tag=` are read by nothing.
17. [x] **S** `Dashboard.jsx`: crashes if `getSettings` fails (`siteConfig = {}` then `.filter`).
18. [x] **S** About 15 call sites show only `err.message` and lose the backend `detail`. Fix: add one `errMsg(err)` helper in `api/index.js`.

Follow-ups found during the 1.4.9 comment pass (each has a `TODO` in the code):
19. [x] **S** `config.py` / `settings.update_truyenwiki`: a domain saved with `https://` gives the cookie domain `.https://…`. Strip the scheme first. (The current setting `wikicv.org` is not affected.)
20. [x] **S** `GET /books/?per_page=0` crashes with ZeroDivisionError. Validate `page` / `per_page` with `Query(ge=1)`.
21. [x] **S** `translate.py` `delete_source_file`, `/parse` and `POST /books` don't `os.path.basename()` the filename (path traversal). `logs.py` checks with `startswith`; use `Path.is_relative_to`.
22. [x] **S** `translate.py` `/check` and the summary task call `t.close()` outside `finally`, so an error leaks a Chrome process.
23. [x] **S** Changing the domain needs a server restart. Re-run `load_truyenwiki_config()` after saving it.
24. [x] **S** `get_cover_image` serves gif/webp covers as `image/png`. Use `mimetypes.guess_type`.

## Phase 2 — Structural refactor (dedupe)

Do these after Phase 1. Each one deletes more code than it adds.

- [x] **M** **One Selenium factory.** `browser.make_driver(headless=False, custom_ua=True)` plus `browser.inject_site_cookies(driver)` replace 5 copies: downloader, extractor, translator, login, and the text-cleaning test. As a side effect, the text-cleaning test and login get the ad-block and timeouts.
- [x] **S** **One chapter parser.** `parse_chapter_html(html) -> (title, paragraphs)` is shared by `downloader.process_chapter` and `text_cleaning.test_cleaning`, so the test then matches real downloads.
- [x] **M** **One downloader loop.** `run`, `run_redownload` and `run_single` are about 90% the same. Collapse them into `_run_batch(chapters, log_tag)`, plus a selection function per mode and one final-status function. Expect about −150 lines.
- [x] **M** **One translator job runner.** The tails of `translate_book` and `retranslate_book` (export, close, unregister, status) are copy-pasted. Collapse them into `_run_job(book_id, select_fn, suffix, status_fn)`. Also drop the `finally: pass` in `_translate_run`.
- [x] **S** **`append_new_chapters(book_id, extracted)`** in extractor, used by continue-extract, update-full, and re-extract of an existing book (this fixes bug #2). It also sets `ready_for_download` and the total in one place.
- [x] **S** **DOCX file endpoints.** Seven near-identical `*-docx` / `*-docx-info` handlers become one `_docx_file(book, suffix)` helper. Keep the URLs, because the frontend uses them.
- [x] **M** **Split `BookDetails.jsx`** (970 lines) into `BookToolbar`, `EditInfoForm` (owns its own form state, which fixes the clobber bug), `CorrectionsModal` (removes `correctionsOpenRef`), `BookHeader`, `DownloadActions`, `TranslateActions`, `DocxLinks` (shared), `CorrectionPreviewModal`, and `ChapterTable`, all under `pages/book-details/`.
- [x] **S** Frontend constants: web-status strings and colors, `POLL_MS = 2000`, the status list derived from `bookStatusColors`, and an `isTranslated(book)` helper.
- [x] **S** `Settings.jsx`: a `<SettingRow k label type />` replaces 5 copied input blocks.
- [x] **S** **One runnable check.** `backend/tests/test_render.py`, plain asserts with no framework, covering the pure functions: `apply_rules` == concatenation of non-removed `diff_rules` segments, `collapse_blank_lines` idempotence, case-insensitive corrections, and `parse_raw_file` splitting with a repeated title on a tiny inline sample. Run it with `.venv/Scripts/python.exe tests/test_render.py`, and add that to the AGENTS.md commands.

## Phase 3 — Features (pick when wanted)

Near-term, building on what exists:
- [ ] **M** **Enforce the daily chapter limits.** Today `chapter_limit_session/nonsession` are only displayed. The downloader should stop (book → `paused`) when today's count for its `session_type` reaches the limit, with a clear message.
- [x] **S** **Auto-switch access mode** when the session quota is exhausted (opt-in setting). This depends on the item above.
- [ ] **M** **Hash-based routing** (`#/book/12`, `#/?tag=x`) in `App.jsx` without a router dependency, so refresh keeps the page and tag links work.
- [ ] **S** **Book notes.** The `books.notes` column exists but isn't shown. Add a textarea in Edit Info (e.g. for series/family-tree notes).
- [ ] **S** **Batch "Update & Download"** from the Updates page for all books with new chapters, run sequentially (one Chrome at a time). → Superseded by Phase 4 (enqueue each book as `update_full`).

Bigger, only when a real need appears:
- [ ] **L** **Multi-source (v2).** This only matters once a second site is used. Sketch: `sources` table (domain, selectors JSON), `books.source_id`, extractor/downloader read selectors from the source. `backend/data/database_schema_v2.sql` holds an older draft; apply it via `_run_migrations`, not the SQL file.
- [ ] **L** **Google profile login.** Draft: `.opencode/plans/profile-login-implementation.md`. The current auto-login only does user/password.
- [ ] **S** Stop storing `account_password` in plaintext, or simply don't persist it (only the cookies are needed after login).

Dropped from the old plan: "Phase 6 — per-book text cleaning". It is covered by `book_corrections` (v1.2–v1.4.7).

## Phase 4 — Download queue & site safety

Goal: set up several books in one go and let them download **one after another** (never 2 at once). The queue survives restarts, stops cleanly when Cloudflare bans the IP, and resumes on its own once the ban ends.

Facts this design rests on (from real use):
- **Chapter pages** are the only rate-sensitive requests. Pacing 4–6 s per chapter has never triggered a ban. Book-info pages and chapter-list pagination are NOT rate-limited by the site, but should still feel human (random jitter).
- **"Đã hết lượt truy cập"** = daily chapter quota for the identity (guest/account), which is handled today by identity rotation.
- **Cloudflare "Error 1006 / 1106 — Access denied / Quyền truy cập bị từ chối"** (screenshots in `DEV/CF-access-denied*.jpg`) = the IP is banned until a fixed moment of the day (exact time unknown → we log and learn it).
- Today a CF ban is not detected at all: every remaining chapter times out, gets marked `failed`, and keeps hitting the banned site. Hence 4A comes first, before the queue can run many books unattended.

Design decisions:
- **One worker, one book at a time.** No parallel downloads, so no shared multi-job rate limiter or global backoff is needed. Slowing down does not lift a CF ban anyway; only waiting for the reset does.
- **The queue lives in the DB** (`download_queue` table), not in a `queue.Queue`, so it survives a server restart overnight (DB = source of truth). A single daemon worker thread reads the next row. A `threading.Event` wakes it on enqueue/resume instead of polling.
- **Every chapter-download action goes through the queue** (download, redownload, single chapter, update-full). If the queue is idle the item starts immediately, so the UX is the same as today. Book info, refresh-info, check-updates and extract are NOT queued (not rate-sensitive); `_ensure_idle` still blocks them for a book that is downloading.
- **Jobs still register/unregister in `_job()`** exactly as today. A queued item is NOT in `_active_downloads`. "Busy" for a book = queued OR active → 409.

Every step below leaves the app runnable. Ship each sub-phase separately (`ship` skill → CHANGELOG + commit).

### 4A — Detect the Cloudflare ban (prerequisite) — S/M — ✅ v1.12.0
- [x] **S** `downloader.py`: `SiteBlockedError` + `detect_site_block(html) -> {code, ray_id, ip} | None` (pure function). Markers: `Error|Lỗi NNNN` + "Access denied / banned your IP / Quyền truy cập bị từ chối / đã chặn địa chỉ IP"; never matches a page with `content-body-wrapper`. Both screenshot texts are samples in `tests/test_render.py`.
- [x] **S** `process_chapter`: the ban page makes the wait time out → `_raise_if_blocked` checks it before counting a failure: `log_request(..., status='blocked')`, page source saved once a day to `logs/cf_block_<date>.html`, raise `SiteBlockedError`. (The `WebDriverWait` was not changed: one timeout per ban is cheap, since the job stops right after.)
- [x] **S** `_process_batch`: `except SiteBlockedError` → stop at once, the chapter stays `pending`, `self._blocked = info`; `run()` → book `paused`.
- [x] **S** Migration: table `site_block_events (id, kind, started_at, last_seen_at, ended_at, code, ray_id, ip)`. `db.record_site_block` (insert, or refresh `last_seen_at` of the open episode) and `db.end_site_block` (called by the first successful chapter of a job). A list helper for the UI is deferred to 4E.
- [x] **S** Statistics: "Blocked (IP ban)" card (`by_status.blocked`); `blocked` also appears in the status filter automatically.
- [ ] Check on the real site: the next real ban → confirm `logs/cf_block_<date>.html` matched (adjust the markers if not).

### 4B — Queue backend — M/L
- [ ] **S** Migration: table `download_queue (id, book_id, action 'download'|'redownload'|'single'|'update_full', params TEXT JSON, status 'queued'|'running'|'done'|'failed'|'cancelled', position REAL, message, created_at, started_at, finished_at)`. DB CRUD: `enqueue`, `next_queued`, `set_queue_status`, `list_queue`, `move_queue_item`, `delete_queue_item`, `clear_finished`.
- [ ] **M** New `services/download_queue.py` (stdlib only):
  - `enqueue(book_id, action, params)`: refuses (False) if the book is already queued/running; sets the wake `Event`.
  - `_worker()` daemon thread: loop → if the queue is paused or blocked, `event.wait(timeout)`; else take the next row → mark running → call the existing `download_book` / `redownload_book` / `download_single_chapter` / update-full body → mark done/failed with a message. The downloader reports the outcome (blocked / quota / cancelled) via return value or attributes.
  - `start_worker()` called from `main.py` startup. On startup, rows left `running` (crash/restart) → back to `queued`.
  - `cancel(item_id)`: queued → `cancelled` (worker never picks it); running → existing `cancel_download(book_id)`.
  - Settings `queue_paused` (0/1) for pause/resume.
  - Explain the threading in comments: daemon thread (dies with the process, never blocks shutdown), `Event.wait(timeout)` (sleep until woken or the timeout), why a DB table instead of `queue.Queue`.
  - At this step nothing routes into the queue yet → no behavior change.
- [ ] **S** Move the update-full background body out of `api/books.py` into a function (e.g. `extractor.update_full(book_id, max_chapters)`) so the worker can call it. No behavior change.
- [ ] **M** New `api/queue.py` (prefix `/api/queue` in `main.py`): `GET /` (items + book title + live progress of the running one + queue state paused/blocked/next probe), `POST /` (enqueue), `POST /{id}/cancel`, `POST /{id}/move?to=up|down|top`, `POST /{id}/retry`, `DELETE /{id}`, `POST /clear-finished`, `POST /pause`, `POST /resume`. Wrappers in `frontend/src/api/index.js`.
- [ ] **S** Switch the endpoints `download`, `redownload`, `single chapter` and `update-full` to `enqueue(...)` (default action). Response: `{"message", "queued": true, "position": n}`. 409 only when the SAME book is already queued/running. `/progress` adds `queued: true, queue_position` while waiting.
- [ ] **S** `cancel-download` endpoint: also cancels the book's queued item.
- [ ] **S** `cancel_all_downloads` on shutdown: running job cancelled; queued items stay queued (they resume after restart).
- Check: enqueue 3 books → they run one after another; restart mid-run → the queue resumes; cancel a queued item → skipped.

### 4C — Queue UI — M
- [ ] **M** New `pages/QueuePage.jsx` + nav entry in `App.jsx`: ordered list (position, cover/title → Book Details, action + params like "redownload 10–50", status badge, live progress of the running item via `getProgress`), per-item actions (Cancel, ↑, ↓, Top, Retry, Remove), header actions (Pause/Resume queue, Clear finished), a banner when blocked ("IP banned since 08:09 — next check 13:30"). Poll with `POLL_MS` while the queue is non-empty.
- [ ] **S** Book Details (`DownloadActions` / `useBookProgress`): show "Queued #n" + Cancel when `progress.queued`; buttons read "Add to queue" while another book is running. Keep polling while queued.
- [ ] **S** BookList: "Queued #n" / "Downloading" badge from one `GET /api/queue` call (polled only while the queue is non-empty).
- [ ] **S** Updates page: "Queue all" button → enqueue `update_full` for every listed book (replaces the Phase 3 batch item).
- Check: `npm run build`; enqueue from Book Details and from Updates, reorder and cancel on the Queue page.

### 4D — Pacing (chapter limiter + human jitter) — S
- [ ] **S** `downloader.py`: one module-level chapter pacer (`threading.Lock` + `next_allowed` time). `pace_chapter()` reserves the next slot (`max(now, next_allowed)`, then `+= uniform(delay_min, delay_max)`), releases the lock, then sleeps until the slot. It replaces the per-job `time.sleep(randint(delay_min, delay_max))`. With one worker this mainly removes the burst when one queued book ends and the next one starts (the pacing carries over between jobs), and it also covers the Text Cleaning test fetch. Decide on `BETWEEN_CHAPTER_PAUSE`: fold it into the pacer or turn it into a setting.
- [ ] **S** Jitter, NOT counted by the pacer: `extractor.scrape_book_info` fixed `sleep(3)` → `uniform(2, 5)`; `_click_page_toward` adds `uniform(1.5, 4)` before each pagination click; identity logins stay as is.
- [ ] **S** Self-check in `tests/` for the pacer's slot logic with a fake clock (slots spaced ≥ delay_min, monotonic, carries over across "jobs").
- Check: tests pass; one download's request timing (Statistics/request_logs) matches today's.

### 4E — Auto-resume after a ban / quota + learn the reset moment — M
- [ ] **M** Worker: when a job ends with `SiteBlockedError`, the item goes back to `queued` at the head, the queue state becomes `blocked`, and the worker sleeps until the next probe.
- [ ] **S** Probe = one plain `requests.get(book_domain)` (already a dependency, no Chrome, one tiny request). Banned = HTTP 403 + CF error markers (`detect_site_block`). Each failed probe updates `last_seen_at` (`db.record_site_block`); the first OK probe sets `ended_at` (`db.end_site_block`) and resumes the queue.
- [ ] **S** Probe schedule: every `block_probe_minutes` (setting, default 30). Once ≥ 1 ended event exists, sleep until the estimated reset − 30 min, then probe every 5 min in that window (sharpens the estimate). The real reset lies between `last_seen_at` and `ended_at`.
- [ ] **S** Quota in queue mode: the existing identity rotation ALWAYS runs first (guest → primary → extra accounts, `_next_identity`, unchanged). Only when every identity hit "Đã hết lượt truy cập" (`_limit_reached`) does the queue stop: the next book would hit the same quota → treat it the same way (item back to the head, kind `quota`, wait `access_limit_wait_minutes` or the learned quota reset, then retry). Same `site_block_events` log.
- [ ] **S** Estimate: `estimate_reset(events)` (pure function) = typical time-of-day of the reset window, e.g. the median of the midpoints between `last_seen_at` and `ended_at`; None with no data. Add a test with sample events.
- [ ] **S** UI: block-history table (start, reset window, duration, code) + "Estimated reset ≈ 07:00 (n samples)" on the Queue page (or Statistics).
- Check: simulate with a fake `detect_site_block` hit → the queue pauses, probes, resumes; the test for `estimate_reset` passes.

Skipped on purpose: parallel workers (one book at a time by choice), a global adaptive backoff (a ban is not lifted by slowing down), per-job Chrome reuse (each job opens/closes its own Chrome as today).

## Known issues

- SQLite "cannot commit – no transaction is active" under concurrent threads was fixed with thread-local connections. If it comes back, serialize writes through a single writer thread.
