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
- [ ] **Check on the real site** (owner, at the next real ban — nothing to trigger on purpose):
  1. **Detected?** Console shows `IP banned by Cloudflare (error 10xx, Ray …) — stopping the download.`; the book is `paused`, not full of `failed` chapters; Statistics shows "Blocked (IP ban)" ≥ 1.
  2. **If detected:** `backend/data/logs/cf_block_<YYYY-MM-DD>.html` exists. Nothing else to do; keep the file as a test sample.
  3. **If NOT detected** (chapters turned `failed` with a timeout error): open the ban page in that Chrome (or any browser on the same IP), press **Ctrl+U**, and save the source as `DEV/cf_block_real.html`. Then ask Claude to fix `detect_site_block` and add that file as a test sample. Reset the wrongly failed chapters with Re-download → failed.
  4. **Note the times** (helps 4E): when the ban started (the Statistics `blocked` row / `site_block_events.started_at`) and, if you notice it, the first moment the site works again in a normal browser. Each later successful download also closes the episode automatically (`ended_at`).

### 4B — Queue backend — M/L — ✅ v1.13.0
- [x] **S** Migration: table `download_queue (id, book_id, action, params JSON, status queued|running|done|failed|cancelled, position REAL, message, created_at, started_at, finished_at)`. DB CRUD: `add_queue_item`, `get_queue_item`, `next_queued_item`, `open_queue_item_for_book`, `queue_position`, `update_queue_item`, `list_queue`, `requeue_running_items`, `delete_queue_item`, `clear_finished_queue`.
- [x] **M** New `services/download_queue.py` (stdlib only): `enqueue` (refuses when the book is queued/running/active, under a `Lock`), a single daemon worker woken by an `Event`, `cancel_item` / `cancel_for_book`, `move_item`, `retry_item` (a new item; the old one stays as history), `delete_item`, `pause` / `resume` (settings `queue_paused`, `queue_pause_reason`), `start_worker` (requeues rows left `running`), `stop` (shutdown). Threading is explained in the module docstring.
  - Outcome → status: ok → `done`; nothing downloaded and all failed → `failed`; cancelled → `cancelled`; **CF ban or every identity limited** (rotation already tried by the downloader) → back to `queued` at the head + queue **paused** with the reason (manual Resume until 4E).
  - The downloader helpers (`download_book`, …) now return the finished downloader so the worker can read `_blocked` / `_limit_reached` / counts.
- [x] **S** The update-full body moved from `api/books.py` to `download_queue.update_full` (cancel is honoured before its download step; a scrape failure now marks the item `failed` instead of only printing).
- [x] **M** New `api/queue.py` (`/api/queue`): `GET /` (items + book title + live progress + paused/reason), `POST /{id}/cancel`, `POST /{id}/move?to=top|up|down`, `POST /{id}/retry`, `DELETE /{id}`, `POST /clear-finished`, `POST /pause`, `POST /resume`. `queueApi` wrappers in `frontend/src/api/index.js`. (No `POST /` enqueue: the book endpoints enqueue; add it if 4C needs it.)
- [x] **S** `download`, `redownload`, `single chapter` and `update-full` enqueue. Response `{"message", "queue_item_id", "queue_position"}` (position None = started at once). 409 only when the SAME book is queued/running. `_ensure_idle` (delete, continue-extract, update-full) also refuses a queued book. `/progress` adds `queue_item_id`, `queue_status`, `queue_position`.
- [x] **S** `cancel-download` also cancels the book's queued item.
- [x] **S** Shutdown: `download_queue.stop()` then `cancel_all_downloads()`; the running item goes back to `queued` and resumes after the restart.
- [x] Check: `tests/test_render.py::check_queue_outcome`, and a worker smoke test with fake downloads (order, duplicate refused, move/cancel, ban → requeue + pause → resume, retry).
- [x] **Check on the real app** (owner): queue 2–3 books from Book Details, then watch `GET http://127.0.0.1:8000/api/queue/` (or the console's `Queue: ...` lines) → they run one after another. Until 4C, the Book Details page only shows the running book; a queued book shows nothing yet (cancel it via `POST /api/queue/{id}/cancel` or `/docs`).

### 4C — Queue UI — M — ✅ v1.14.0
- [x] **M** New `pages/QueuePage.jsx` + "Queue" nav entry: running → queued (with #) → recently finished; book title → Book Details; action + params ("Re-download chapters 10–50"); status badge; live chapter progress / identity / limit wait of the running item (from `GET /api/queue`); message + time for the others. Row actions: Top, ↑, ↓, Cancel (queued/running), Retry, Remove (finished). Header: Running/Paused, Pause/Resume, Clear finished. A red banner with the reason when the queue stopped itself (ban / daily limit). Polls every `POLL_MS` while the page is open.
- [x] **S** Book Details: a queued book counts as busy in `useBookProgress` (polling continues, only the cancel button shows, labelled "Remove from Queue"). `BookHeader` shows "In the download queue: #n" or "Update & Download: checking the site…". (The buttons do not read "Add to queue": the queue position appears right after the click instead.)
- [x] **S** BookList: "Queued #n" / "Downloading" badge next to the status; the ⬇ button is hidden for those books. One `GET /api/queue` per load, re-polled only while the queue has open items.
- [x] **S** Updates page: "Queue Update & Download" per row and "Queue all (n) for Update & Download" (sequential requests, keeps the list order; already-queued books are reported).
- Shared in `constants.js`: `queueStatusColors`, `QUEUE_ACTION_LABELS`, `queueBadgeText()`.
- [x] **Check on the real app** (owner): queue 2–3 books (Book Details / BookList ⬇ / Updates "Queue all") → the Queue page shows them in order, the running one with live progress; Top/↑/↓ reorder; Cancel on a queued one → `cancelled`; Book Details of a queued book → "In the download queue: #n" + "Remove from Queue".

### 4D — Simple chapter delay + human jitter — S — ✅ v1.14.1
Measured before the change (last 3,000 chapters in `request_logs`): the real gap between two chapter requests was **6–11 s, median 8 s** (setting 4–6 s + a hidden extra 2–4 s pause + ~0.5 s load/save). That is the rate known to be safe.
- [x] **S** One sleep per chapter: `random.uniform(delay_min, delay_max)` (floats, not whole seconds). `BETWEEN_CHAPTER_PAUSE` removed. Code defaults 6 / 10; settings read with `float()`.
- [x] **S** One-time migration: saved delay exactly 4 / 6 → 6 / 10 (= old setting + removed pause, same real rate). Values you chose yourself are left alone. Settings hint: "Seconds between two chapter requests".
- [x] **S** Jitter, not tied to the chapter delay: book info `sleep(3)` → `uniform(2, 5)`; `uniform(1.5, 4)` before each pagination click.
- Decided against: the slot pacer (Lock + next-allowed time). With one book at a time it adds little over the plain sleep and is harder to read. Build it only if parallel downloads come back (see "Later" below).
- [x] **Check on the real app** (owner): after a day of downloading, the request-log gaps should still have a median of ~8 s (ask Claude to measure, same query as above).

### 4E — Auto-resume after a ban / quota + learn the reset moment — M — ✅ v1.15.0
- [x] **M** Worker: a job stopped by a Cloudflare ban (`cf_ban`) or by every identity at the daily limit (`quota`; the identity rotation always runs first) → item back to the head, queue in an **automatic wait** (settings `queue_wait_kind`, `queue_next_check_at`; survives a restart). A manual Pause/Resume ends it.
- [x] **S** Probe (`_probe_site`): one plain `requests.get(book_domain)`, logged as request type `probe`. The ban page → still banned (`record_site_block` refreshes `last_seen_at`); any other answer → ban over (`end_site_block`, resume). A network error → unknown, check later. A CF JS challenge ≠ ban, so it can never strand the queue; if the IP is still banned, the next chapter hits the ban page and the queue waits again.
- [x] **S** Schedule (`next_check_time`, pure): every `block_probe_minutes` (default 30, in Settings) for bans / `access_limit_wait_minutes` (default 60) for quota; inside the window [estimate − 30 min, estimate + 60 min] every 5 min (ban) / 15 min (quota); a long interval is cut to the next window start.
- [x] **S** Quota: no cheap probe exists, so when due the queue just resumes and the job retries (rotation again). A `quota` episode is recorded by the worker and closed by the downloader's next successful chapter (which also closes a ban opened by a manual download).
- [x] **S** `estimate_reset(events)` (pure): median time-of-day of the middle of [`last_seen_at`, `ended_at`], only from episodes whose window ≤ 2 h (vague ones are ignored). `ponytail:` resets around midnight would need a circular mean.
- [x] **S** Queue page: red banner for the automatic wait (reason, next check time, "usual reset ≈ HH:MM (n episodes)"); collapsible block history (kind, started, reset window, code/IP).
- [x] **S** Frequent-ban advice: ≥ 2 `cf_ban` episodes in 7 days → amber banner "raise the chapter delay or add reading breaks".
- [x] Check: `tests/test_render.py::check_reset_estimate_and_schedule`; a smoke test on a scratch DB with fake downloads/probe (ban → still banned → rescheduled → over → resume; quota → retry → done); one real probe of the site (HTTP 200 → not banned).
- [ ] **Check on the real app** (owner, at the next real ban or daily limit): the Queue page shows the red "waiting" banner with a next-check time; the console prints `Queue: still banned - next check HH:MM` at each check; after the reset the queue resumes by itself; the block history gets a row with a reset window of ≤ 5–30 min. After a few episodes, "usual reset ≈ …" appears.

Later — only when needed:
- [ ] **S** **Reading breaks** — when bans become frequent (4E advice): every random 15–30 chapters, one long pause of 30–90 s, in the plain `_process_batch` loop (a counter + one sleep; setting, default off).
- [ ] **M** **Slot pacer** (`threading.Lock` + next-allowed time, start-to-start gaps shared by all jobs) — only if parallel downloads ever come back.

Skipped on purpose: parallel workers (one book at a time by choice), a global adaptive backoff (a ban is not lifted by slowing down), per-job Chrome reuse (each job opens/closes its own Chrome as today).

## Known issues

- SQLite "cannot commit – no transaction is active" under concurrent threads was fixed with thread-local connections. If it comes back, serialize writes through a single writer thread.
