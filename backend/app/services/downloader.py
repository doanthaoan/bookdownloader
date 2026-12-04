"""
Chapter downloader — fetches chapter pages from the book site with Selenium
and stores the cleaned text in the database.

How a download works (big picture):
1. The API creates a `TruyenWikiDownloader(book_id)` in a background thread.
2. A run method (`run`, `run_redownload`, `run_single`) picks the chapters to
   fetch, then enters `_job()`, which:
     - registers the downloader in `_active_downloads` (one job per book),
     - opens Chrome and starts with the first access identity (guest),
     - ALWAYS closes Chrome and unregisters at the end, even on errors.
3. `_process_batch()` loops over the chapters. For each one,
   `process_chapter()` loads the page, applies the GLOBAL text-cleaning rules
   and saves title + body to the `chapters` table (the DB is the source of
   truth; see docx_exporter.py).
   When the site answers "Đã hết lượt truy cập" (access limit reached), the
   chapter is NOT marked failed: the job switches to the next identity
   (guest → primary account → extra accounts) and retries the same chapter.
   An account is logged in fresh with its saved username/password in this
   same Chrome (login.login_with_password); one whose login fails is skipped.
   When every identity is used up it stops ('paused') or waits and starts
   over, depending on the `access_limit_action` setting.
   When Cloudflare bans the IP ("Error 1006/1106 — Access denied"), the job
   stops at once (SiteBlockedError, book → 'paused', chapter stays 'pending')
   and the ban is recorded in `site_block_events`.
4. At the end the book status is updated. No DOCX is written here: the user
   reviews/corrects the book first and exports it on demand (Export button →
   `POST /api/books/{id}/export-corrected`).

The API polls `get_download_progress()` to show live progress in the UI.
"""

import json
import random
import re
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from colorama import Fore, init
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from app.config import (COOKIE_KEYS, STATIC_COOKIES, TRUYENWIKI, get_cookies,
                        logs_dir)
from app.database import get_database
from app.services.browser import inject_site_cookies, is_logged_in, load_page, make_driver
from app.services.docx_exporter import collapse_blank_lines, drop_repeated_title
from app.services.login import login_with_password
from app.services.text_cleaner import TextCleaner

# colorama: makes the Fore.* colour codes work in the Windows console.
# autoreset=True resets the colour after every print().
init(autoreset=True)

# Extra pause (seconds, random in this range) between two chapters, ON TOP of
# the configurable `download_delay_min/max` that is waited after each page load.
# Kept on purpose so the request rate stays the same as before (being gentle
# with the site protects the account from rate limits).
# TODO: make this a setting (e.g. `download_pause_min/max`) if you want to tune it from the UI.
BETWEEN_CHAPTER_PAUSE = (2, 4)

# Text the site shows instead of the chapter when the current identity (guest
# or account) has used up its access quota:
#   <div style="margin-top: 2rem; text-align: center">Đã hết lượt truy cập.</div>
ACCESS_LIMIT_MARKER = "Đã hết lượt truy cập"


class AccessLimitError(Exception):
    """The site refused the chapter because the access quota is used up.

    Deliberately NOT a ValueError: callers treat it as "switch identity and
    retry", not as "this chapter is broken".
    """


class SiteBlockedError(Exception):
    """Cloudflare banned our IP ("Error 1006/1106 — Access denied").

    Unlike AccessLimitError, switching identity does not help (the ban is per
    IP, until a fixed moment of the day), so the whole job stops at once and
    the chapter stays 'pending'.

    Attributes:
        info: the dict from detect_site_block() ({'code', 'ray_id', 'ip'}).
    """

    def __init__(self, info: dict):
        # super().__init__(msg) stores the message, so str(err) prints it.
        super().__init__(f"IP banned by Cloudflare (error {info.get('code')}, Ray {info.get('ray_id')})")
        self.info = info


# Cloudflare "Access denied" page, seen in English and Vietnamese
# (screenshots in DEV/CF-access-denied*.jpg):
#   "Error 1106 · Ray ID: a61f1e08fd9a0442 · Access denied ·
#    The owner of this website (wikicv.org) has banned your IP address (2405:...)."
#   "Lỗi 1006 · Mã định danh Ray: a60769a159c4dd9a · Quyền truy cập bị từ chối ·
#    Chủ sở hữu trang web này (wikicv.org) đã chặn địa chỉ IP của bạn (113.163.232.11)."
# `(?:...)` is a non-capturing group (alternatives without creating a group);
# `(\d{4})` captures the 4-digit code. `\s*:?\s*` = optional colon and spaces.
CF_ERROR_RE = re.compile(r'(?:Error|Lỗi)\s+(\d{4})')
CF_RAY_RE = re.compile(r'Ray(?:\s+ID)?\s*:?\s*([0-9a-f]{16})')
# The IP is shown in parentheses: IPv4 digits/dots or IPv6 hex/colons.
CF_IP_RE = re.compile(r'\(([0-9a-fA-F:.]{7,})\)')
CF_DENIED_MARKERS = ("Access denied", "banned your IP", "Quyền truy cập bị từ chối", "đã chặn địa chỉ IP")


def detect_site_block(html: str) -> dict | None:
    """Recognise Cloudflare's "IP banned" error page.

    Args:
        html: the page source of whatever the browser shows now.

    Returns:
        {'code': '1006', 'ray_id': 'a607...', 'ip': '113.163.232.11'} when the
        page is the ban page (any value may be None if not found), else None.

    A real chapter page always has `content-body-wrapper`, so it is never
    reported as a ban even if the chapter text mentions "Error 1006".
    Pure function (no browser/DB) so tests/test_render.py can check it.
    """
    # Cheap substring checks first, so normal pages skip the HTML parse.
    if 'content-body-wrapper' in html or 'Ray' not in html:
        return None
    # get_text(" ") joins text nodes with spaces: the code and "Error" may sit in
    # different tags (<span>Error</span><span>1006</span>). split()/join
    # collapses every whitespace run to one space so the regexes stay simple.
    text = " ".join(BeautifulSoup(html, 'html.parser').get_text(" ").split())
    code = CF_ERROR_RE.search(text)
    if not code or not any(m in text for m in CF_DENIED_MARKERS):
        return None
    ray, ip = CF_RAY_RE.search(text), CF_IP_RE.search(text)
    # `m.group(1) if m else None`: the captured text, or None when no match.
    return {'code': code.group(1),
            'ray_id': ray.group(1) if ray else None,
            'ip': ip.group(1) if ip else None}

# ---------------------------------------------------------------------------
# Active-download registry
# ---------------------------------------------------------------------------
# Maps book_id -> TruyenWikiDownloader for every download that is running now.
# Used for: progress polling, cancellation, and the "one job per book" rule.
# Downloads run in background threads, so access is guarded by a Lock:
# without it, two threads could both see "not running" and both register.
_active_downloads = {}
_registry_lock = threading.Lock()


def register_download(book_id: int, downloader) -> bool:
    """Register a downloader as the active job for a book.

    Returns:
        True if registered; False (and nothing registered) if a download is
        already running for this book, so a second run cannot race the first
        on cookies / DB writes.
    """
    # `with lock:` acquires the lock and releases it automatically when the
    # block ends (even if an exception happens inside).
    with _registry_lock:
        if book_id in _active_downloads:
            return False
        _active_downloads[book_id] = downloader
        return True


def unregister_download(book_id: int):
    """Remove a book from the registry. `pop(key, None)` = no error if absent."""
    with _registry_lock:
        _active_downloads.pop(book_id, None)


def cancel_download(book_id: int) -> bool:
    """Ask an active download to stop.

    Cancellation is cooperative: we only set a flag. The download loop checks
    the flag before each chapter, so the current chapter finishes first.

    Returns:
        True if a download was running (flag set), False otherwise.
    """
    downloader = _active_downloads.get(book_id)
    if downloader:
        downloader._cancel_flag = True
        return True
    return False


def cancel_all_downloads():
    """Cancel every active download (called on server shutdown)."""
    # list(...) makes a copy of the keys, because the dict may change while we loop.
    for book_id in list(_active_downloads.keys()):
        cancel_download(book_id)


def is_download_active(book_id: int) -> bool:
    """True if a downloader is currently registered for this book."""
    return book_id in _active_downloads


def get_download_progress(book_id: int) -> dict | None:
    """Return live progress info for an active download, or None if not active.

    The counters are plain attributes on the downloader object that the
    background thread updates while it works; reading them from the API
    thread is safe enough for display purposes (ints are replaced atomically).
    """
    dl = _active_downloads.get(book_id)
    if not dl:
        return None
    return {
        "book_id": book_id,
        "cancelled": dl._cancel_flag,
        "success_count": dl._success_count,
        "fail_count": dl._fail_count,
        "total": dl._remaining_count,
        "current_index": dl._current_index,
        "current_title": dl._current_title,
        # Which identity is downloading now ('guest', 'primary account', username).
        "identity": dl._identities[dl._identity_idx]['label'] if dl._identities else '',
        # Seconds left while waiting for the access quota to reset, else 0.
        "wait_seconds": max(0, int(dl._waiting_until - time.time())) if dl._waiting_until else 0,
    }


def strip_inline_html(text: str) -> str:
    """Remove HTML tags that the site left as escaped TEXT inside a paragraph.

    Some author notes arrive as `&lt;a ...&gt;&lt;span ...&gt;chương 59&lt;/span&gt;&lt;/a&gt;`
    inside a <p>, so `p.get_text()` returns literal tags. We keep only their text.

    Args:
        text: one paragraph's text (already un-escaped by BeautifulSoup).

    Returns:
        The text without tags; each `<br>` becomes a paragraph break ("\\n\\n").
        Text with no tag-looking "<" is returned unchanged (fast path, and keeps
        a literal "a < b" safe).
    """
    if not re.search(r'</?[a-zA-Z]', text):
        return text
    # `(?i)` = case-insensitive; matches <br>, <br/>, <BR />. The `\s*` on both
    # sides eats the spaces around it so the new paragraphs have no stray padding.
    text = re.sub(r'(?i)\s*<br\s*/?>\s*', '\n\n', text)
    # Parse the text again as HTML: get_text() drops the tags, keeps their content.
    return BeautifulSoup(text, 'html.parser').get_text()


def parse_chapter_html(html: str, cleaner: TextCleaner) -> tuple:
    """Extract and globally clean the title + body of a chapter page.

    Used by the downloader AND by the Text Cleaning "Test" endpoint, so the
    test always shows exactly what a real download would store.

    Args:
        html: full page HTML (driver.page_source).
        cleaner: a TextCleaner; only the GLOBAL Text Cleaning rules are applied.
            Per-book corrections are applied later, at DOCX export time, so they
            stay idempotent (the DB keeps the un-corrected text).

    Returns:
        (title_text, body_text). body_text holds the paragraphs joined by a blank
        line ("\\n\\n"), the storage format for downloaded books.

    Raises:
        AccessLimitError: if the page is the site's "access limit reached" notice.
        ValueError: if the page has no chapter content div, or it holds no text.
    """
    soup = BeautifulSoup(html, 'html.parser')

    # Checked first: the notice may replace the content div or sit inside it.
    # `string=lambda ...` makes find() match a <div> whose own text contains the marker.
    if soup.find('div', string=lambda t: t and ACCESS_LIMIT_MARKER in t):
        raise AccessLimitError(f"Access limit reached ({ACCESS_LIMIT_MARKER}).")

    content_tag = soup.find('div', {'class': 'content-body-wrapper'})
    if not content_tag:
        raise ValueError("Could not find content-body-wrapper after waiting.")

    # The page has two <p class="book-title">: [0] = book name, [1] = chapter title.
    title_tags = soup.find_all('p', {'class': 'book-title'})
    if len(title_tags) > 1:
        title_tag = title_tags[1]
    elif title_tags:
        title_tag = title_tags[0]
    else:
        title_tag = None  # the caller falls back to "Chương N" at export time
    title_text = cleaner.clean(title_tag.get_text()).strip() if title_tag else ""

    # List comprehension: clean every non-empty <p> inside the content div.
    # Escaped HTML is stripped BEFORE the global rules, so they see plain text.
    cleaned_paragraphs = [
        cleaner.clean(strip_inline_html(p.get_text())).strip()
        for p in content_tag.find_all('p')
        if p.get_text().strip()
    ]
    # Collapse blank-line runs so stored content never has several empty lines,
    # then drop the chapter title the page often repeats as the first paragraph(s).
    body_text = drop_repeated_title(title_text, collapse_blank_lines("\n\n".join(cleaned_paragraphs)))
    if not body_text.strip():
        # Saving "" would mark the chapter completed with no text; fail it instead
        # so it shows up for Re-download (the message becomes its error note).
        raise ValueError("Empty content: the chapter page has no text paragraphs.")
    return title_text, body_text


class TruyenWikiDownloader:
    """Downloads the chapters of ONE book. Create one instance per job."""

    def __init__(self, book_id: int):
        """Load the book, its chapters and the download settings from the DB.

        Chrome is NOT started here — it is started inside `_job()` only after
        the job is registered, so a refused duplicate job never opens a browser.

        Args:
            book_id: id of the book to download.

        Raises:
            ValueError: if the book does not exist.
        """
        self._cancel_flag = False

        self.db = get_database()
        self.cleaner = TextCleaner()

        self.book = self.db.get_book(book_id)
        if not self.book:
            raise ValueError(f"Book id={book_id} not found in database.")

        self.book_id = book_id
        # seo_title_basic is the ASCII slug (e.g. "su-ton-nguoi-mau") used in file names.
        self.book_name = self.book['seo_title_basic']
        self.domain = TRUYENWIKI['book_domain']
        # urlparse("https://wikicv.org").hostname -> "wikicv.org" (used in request logs)
        self.domain_host = urlparse(self.domain).hostname or 'wikicv.org'
        # Access identities, tried in order when the site's access limit is hit:
        # guest first, then the primary account, then the extra accounts.
        # Built in _start_browser(); session_type follows the identity in use
        # ('non_session' = guest, 'session' = an account) for the request logs.
        self._identities = []
        self._identity_idx = 0
        self.session_type = 'non_session'
        # What to do when every identity is limited: 'stop' (book → paused) or
        # 'wait' (sleep N minutes, then start over from guest).
        # `(a or 'x').strip() or 'x'` = use the default when the setting is missing OR blank.
        self.limit_action = (self.db.get_setting('access_limit_action') or 'stop').strip() or 'stop'
        self.limit_wait_minutes = int(self.db.get_setting('access_limit_wait_minutes') or '60')
        self._limit_reached = False   # True once every identity is used up and we stop
        self._waiting_until = None    # epoch seconds while waiting for the quota to reset
        # detect_site_block() info once Cloudflare banned the IP (job stops), else None.
        # TODO: Phase 4E — the queue reads this to wait for the ban to end and resume.
        self._blocked = None
        # False until the first successful chapter of this job closed any open
        # ban record (see _process_batch), so it is done once, not per chapter.
        self._ban_end_checked = False

        # Timing settings (strings in the DB → converted to int).
        self.page_load_timeout = int(self.db.get_setting('page_load_timeout') or '15')
        self.delay_min = int(self.db.get_setting('download_delay_min') or '4')
        self.delay_max = int(self.db.get_setting('download_delay_max') or '6')

        # Log paths. logs_dir() returns an absolute Path object;
        # `Path / "name"` joins a file name onto the folder.
        self.success_log = logs_dir() / f"{self.book_id}_{self.book_name}_success.txt"
        self.failure_log = logs_dir() / f"{self.book_id}_{self.book_name}_failure.txt"

        self.driver = None  # created in _job()

        # Progress counters read by get_download_progress(). Initialised here so
        # polling works even before the first chapter starts.
        self._remaining_count = 0
        self._success_count = 0
        self._fail_count = 0
        self._current_index = 0
        self._current_title = ''

        # All chapters of the book, ordered by chapter_order (DB is the source of truth).
        self.chapters = self.db.get_chapters_by_book(self.book_id)
        if not self.chapters:
            print(f"{Fore.YELLOW}Warning: no chapters found for book id={book_id}. "
                  f"Run chapter extraction first.")

    # ------------------------------------------------------------------
    # Browser setup
    # ------------------------------------------------------------------

    def _start_browser(self):
        """Open Chrome (browser.make_driver) and start with the first identity (guest)."""
        self.driver = make_driver()
        self._identities = self._build_identities()
        self._use_identity(0)

    def _build_identities(self) -> list:
        """List the access identities in fallback order: guest, primary, extras.

        Returns:
            list of dicts {'label', 'session_type', 'cookies', 'username', 'password'}.
            Guest has cookies=None and no credentials. An account with a saved
            username+password is logged in with them (login_with_password);
            its saved cookies are only a fallback for accounts with no password.

        An account with neither a password nor login cookies is skipped.
        """
        identities = [{'label': 'guest', 'session_type': 'non_session', 'cookies': None}]
        # get_cookies() always contains STATIC_COOKIES, so look for a real login cookie.
        primary = get_cookies()
        user = self.db.get_setting('account_username')
        pw = self.db.get_setting('account_password')
        if (user and pw) or any(primary.get(k) for k in COOKIE_KEYS):
            identities.append({'label': user or 'primary account', 'session_type': 'session',
                               'cookies': primary, 'username': user, 'password': pw})
        for acc in self.db.get_site_accounts():
            cookies = json.loads(acc['cookies'] or '{}')
            if (acc['username'] and acc['password']) or cookies:
                # `{**a, **b}` merges two dicts; b (static cookies) wins on duplicates,
                # matching get_cookies().
                identities.append({'label': acc['username'], 'session_type': 'session',
                                   'cookies': {**cookies, **STATIC_COOKIES},
                                   'username': acc['username'], 'password': acc['password']})
        return identities

    def _use_identity(self, idx: int) -> bool:
        """Switch the browser to identity number `idx` (no Chrome restart).

        Returns:
            True if the identity is usable: guest, or an account that really
            got logged in. False if the login failed (wrong password, or dead
            cookies for an account without a password) — the caller skips it.

        Side effects: clears the browser's cookies (logs the previous account
        out), then for an account either runs the full password login in THIS
        browser, or injects its saved cookies and checks them. The active
        identity (`_identity_idx`, `session_type`) changes only on success, so
        progress/request logs never name an account that is not logged in.
        """
        ident = self._identities[idx]
        label = f"{ident['label']} ({idx + 1}/{len(self._identities)})"
        if not ident['cookies']:  # guest
            # Clears every domain (forum included), unlike driver.delete_all_cookies().
            self.driver.execute_cdp_cmd('Network.clearBrowserCookies', {})
            self._identity_idx, self.session_type = idx, ident['session_type']
            print(f"{Fore.CYAN}Access identity: {label}")
            return True

        print(f"{Fore.CYAN}Access identity: {label} — logging in...")
        # try/except: this runs inside `except AccessLimitError` in
        # _process_batch, where a new exception would skip the sibling
        # `except Exception` and kill the whole job (book stuck 'in_progress').
        # A broken login just makes this account unusable.
        try:
            ok, message = self._login(ident)
        except Exception as e:
            ok, message = False, f"Login error: {e}"
        # Without this check, a not-logged-in account browses as a guest, hits
        # the guest limit on its first chapter and is wrongly reported as "limited".
        if not ok:
            # Back to a clean guest browser: the half-done login may have left cookies.
            self.driver.execute_cdp_cmd('Network.clearBrowserCookies', {})
            self._identity_idx, self.session_type = 0, 'non_session'
            print(f"{Fore.RED}Access identity: {label} NOT logged in: {message} Skipping.")
            self.log_event(self.failure_log, f"NOT LOGGED IN ({ident['label']}): {message}")
            return False
        self._identity_idx, self.session_type = idx, ident['session_type']
        print(f"{Fore.CYAN}Access identity: {label} — logged in")
        return True

    def _login(self, ident: dict) -> tuple:
        """Log the browser in as account `ident`.

        Tries the saved username/password first (saved cookies expire, the
        password does not); if that fails or there is no password, falls back
        to injecting the account's saved cookies (they may still be valid).

        Returns:
            (ok, message) like login.login_with_password.

        Side effects: browser navigation and cookie changes.
        """
        message = "No saved password."
        if ident.get('password'):
            # login_with_password clears all cookies first.
            ok, message = login_with_password(self.driver, ident['username'], ident['password'])
            if ok:
                return True, message
        # Saved cookies hold a real login only if a known login cookie is set
        # (STATIC_COOKIES are always merged in, so `cookies` is never empty).
        if any(ident['cookies'].get(k) for k in COOKIE_KEYS):
            self.driver.execute_cdp_cmd('Network.clearBrowserCookies', {})
            inject_site_cookies(self.driver, ident['cookies'])
            if is_logged_in(self.driver):
                return True, "Logged in with saved cookies."
            message += " Saved cookies expired too."
        return False, message

    def _next_identity(self) -> bool:
        """Move to the next identity that is really logged in.

        Returns:
            True if one was found (now active), False if none is left or the
            user cancelled (each login can take up to a minute, so Cancel is
            checked before every attempt).
        """
        # range(a, b) = a, a+1, ..., b-1: every identity after the current one.
        # Fixed when the loop starts, so a failed login resetting
        # _identity_idx to guest does not restart the scan.
        for idx in range(self._identity_idx + 1, len(self._identities)):
            if self._cancel_flag:
                return False
            if self._use_identity(idx):
                return True
        return False

    def _wait_for_limit_reset(self) -> bool:
        """Called when every identity is limited. Wait if the settings say so.

        Returns:
            True after waiting `access_limit_wait_minutes` (the caller starts
            over from guest); False when the action is 'stop' or the user
            cancelled during the wait.

        Sleeps in 1-second steps so Cancel takes effect quickly.
        """
        if self.limit_action != 'wait':
            return False
        self._waiting_until = time.time() + self.limit_wait_minutes * 60
        print(f"{Fore.YELLOW}All identities limited — waiting {self.limit_wait_minutes} min before retrying.")
        try:
            while time.time() < self._waiting_until and not self._cancel_flag:
                time.sleep(1)
        finally:
            self._waiting_until = None
        return not self._cancel_flag

    @contextmanager
    def _job(self):
        """Context manager wrapping one download job. Use as `with self._job(): ...`.

        `@contextmanager` turns this generator into a `with` block helper:
          - code before `yield` runs when the `with` block starts,
          - the body of the `with` block runs at the `yield`,
          - code in `finally` runs when the block ends — normally OR because
            of an exception.

        This guarantees the two invariants that used to break:
          1. Chrome is always closed (no orphan chrome.exe processes).
          2. The book is always unregistered (otherwise it stays "active"
             forever and every new download returns HTTP 409).

        Raises:
            RuntimeError: if a download is already running for this book.
        """
        if not register_download(self.book_id, self):
            raise RuntimeError(f"A download is already running for book id={self.book_id}.")
        try:
            self._start_browser()
            yield
        finally:
            if self.driver:
                try:
                    self.driver.quit()
                except Exception as e:  # browser may already be dead; never mask the real error
                    print(f"{Fore.YELLOW}Could not close Chrome cleanly: {e}")
                self.driver = None
            unregister_download(self.book_id)

    # ------------------------------------------------------------------
    # Per-chapter work
    # ------------------------------------------------------------------

    def log_event(self, log_path, message: str):
        """Append a timestamped line to a per-book log file (write-only audit trail).

        `'a'` opens the file in append mode (created if missing).
        `time.strftime('%X %x')` = local time + date, e.g. "14:03:12 10/18/26".
        """
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(f"{time.strftime('%X %x')}: {message}\n")

    def process_chapter(self, chapter: dict) -> tuple:
        """Download one chapter page, clean it, and save it to the DB.

        Args:
            chapter: a row from the `chapters` table (dict).

        Returns:
            (chapter_title, full_url)

        Raises:
            ValueError: for translated chapters (they have no web page).
            Exception: if the page fails to load or has no content.

        Side effects: updates chapters.chapter_title / chapter_content and
        writes a row to request_logs (success or failure).
        """
        chapter_url = chapter['chapter_url']
        # Translated books use placeholder URLs like "translate://12/3".
        if chapter_url.startswith("translate://"):
            raise ValueError(
                "Translated chapter — cannot be downloaded from the web. "
                "This book was created by the Translate tool; its DOCX is built by translation."
            )
        # Chapter URLs are stored relative ("/truyen/abc/chuong-1") so the domain
        # can change; old absolute URLs are still accepted.
        full_url = chapter_url if chapter_url.startswith("http") else self.domain + chapter_url

        # --- Load the page and wait for the chapter text ---
        t0 = time.time()
        try:
            load_page(self.driver, full_url)
            # WebDriverWait polls the page until the condition is true or the
            # timeout (seconds) passes; then it raises TimeoutException.
            # any_of = stop waiting as soon as EITHER the chapter text OR the
            # access-limit notice is on the page (no 15 s timeout on the limit page).
            wait = WebDriverWait(self.driver, self.page_load_timeout)
            wait.until(EC.any_of(
                EC.presence_of_element_located((By.CLASS_NAME, "content-body-wrapper")),
                EC.text_to_be_present_in_element((By.TAG_NAME, "body"), ACCESS_LIMIT_MARKER),
            ))
            duration_ms = int((time.time() - t0) * 1000)
        except Exception as e:
            duration_ms = int((time.time() - t0) * 1000)
            # The ban page has neither the chapter nor the limit notice, so the
            # wait times out and lands here (one page_load_timeout per ban —
            # cheap, the job stops right after). Check it BEFORE counting a
            # normal failure.
            self._raise_if_blocked(full_url, chapter, duration_ms)
            self.db.log_request("chapter", "failed", session_type=self.session_type,
                                domain=self.domain_host, url=full_url, book_id=self.book_id,
                                chapter_id=chapter["id"], error=str(e), duration_ms=duration_ms)
            raise  # bare `raise` re-raises the same exception to the caller

        # Anti-bot cooldown: random delay from DB settings (randint includes both ends).
        time.sleep(random.randint(self.delay_min, self.delay_max))

        # --- Parse + clean the rendered HTML (shared with the Text Cleaning test) ---
        try:
            title_text, body_text = parse_chapter_html(self.driver.page_source, self.cleaner)
        except AccessLimitError as e:
            # Own status so Statistics can tell quota hits from real failures.
            self.db.log_request("chapter", "limited", session_type=self.session_type,
                                domain=self.domain_host, url=full_url, book_id=self.book_id,
                                chapter_id=chapter["id"], error=str(e), duration_ms=duration_ms,
                                detail=self._identities[self._identity_idx]['label'])
            raise
        except ValueError as e:
            self.db.log_request("chapter", "failed", session_type=self.session_type,
                                domain=self.domain_host, url=full_url, book_id=self.book_id,
                                chapter_id=chapter["id"], error=str(e), duration_ms=duration_ms)
            raise

        self.db.update_chapter_title(chapter['id'], title_text)
        self.db.update_chapter_content(chapter['id'], body_text)

        self.db.log_request("chapter", "success", session_type=self.session_type,
                            domain=self.domain_host, url=full_url, book_id=self.book_id,
                            chapter_id=chapter["id"], detail=title_text, duration_ms=duration_ms)

        return title_text, full_url

    def _raise_if_blocked(self, full_url: str, chapter: dict, duration_ms: int):
        """Raise SiteBlockedError if the browser shows Cloudflare's IP-ban page.

        Args:
            full_url: chapter URL that was requested (for the request log).
            chapter: the chapter row being downloaded.
            duration_ms: page-load time so far (for the request log).

        Returns:
            None when the page is not the ban page (the caller carries on).

        Side effects on a ban: request_logs row with status 'blocked',
        site_block_events row opened (or its last_seen_at refreshed), and the
        page source saved ONCE per day to logs/cf_block_<YYYY-MM-DD>.html so the
        detection markers can be checked against the real HTML.
        """
        try:
            html = self.driver.page_source
        except Exception:
            return  # browser dead: let the caller's normal error handling run
        info = detect_site_block(html)
        if not info:
            return
        self.db.log_request("chapter", "blocked", session_type=self.session_type,
                            domain=self.domain_host, url=full_url, book_id=self.book_id,
                            chapter_id=chapter["id"], duration_ms=duration_ms,
                            error=f"Cloudflare error {info['code']} (IP {info['ip']})",
                            detail=info['ray_id'])
        self.db.record_site_block('cf_ban', code=info['code'], ray_id=info['ray_id'], ip=info['ip'])
        sample = logs_dir() / f"cf_block_{time.strftime('%Y-%m-%d')}.html"
        if not sample.exists():
            # Path.write_text opens, writes and closes the file in one call.
            sample.write_text(html, encoding='utf-8')
        raise SiteBlockedError(info)

    def _process_batch(self, chapters: list, log_tag: str = "") -> tuple:
        """Download a list of chapters one by one (shared by all run modes).

        Args:
            chapters: chapter rows to download, in order.
            log_tag: prefix for success-log lines, e.g. "[REDOWNLOAD] ".

        Returns:
            (success_count, fail_count, cancelled)

        A failure on one chapter is recorded (chapter → 'failed') and the loop
        continues with the next one. An access-limit page is NOT a failure:
        the chapter stays as it was, the next identity is used and the SAME
        chapter is retried; when no identity is left, `_wait_for_limit_reset`
        either waits and starts over, or sets `_limit_reached` and the loop stops.
        A Cloudflare IP ban sets `_blocked` and stops the loop at once (the
        chapter is not marked failed, no identity switch).
        Each chapter is saved to the DB as soon as it is downloaded, so a crash
        mid-loop loses nothing already fetched. No DOCX is written here.
        """
        self._remaining_count = len(chapters)
        self._success_count = self._fail_count = 0  # chained assignment: both become 0
        cancelled = False

        # enumerate(..., 1) yields (1, ch1), (2, ch2), ... — index starts at 1.
        for index, chapter in enumerate(chapters, 1):
            self._current_index = index
            self._current_title = chapter['chapter_title']

            if self._cancel_flag:
                print(f"{Fore.YELLOW}Download cancelled by user.")
                cancelled = True
                break

            # `while True` retries the same chapter: `continue` = try again
            # with the new identity, `break` = done with this chapter.
            while True:
                try:
                    title, full_url = self.process_chapter(chapter)
                    self.log_event(self.success_log, f"{log_tag}{full_url}")
                    self.db.update_chapter_status(chapter_id=chapter['id'], status='completed')
                    self._success_count += 1
                    print(f"{Fore.GREEN}Success: {Fore.WHITE}{title} ({index}/{len(chapters)})")
                    if not self._ban_end_checked:
                        # A chapter loaded → any recorded ban is over. ended_at
                        # is only an upper bound of the real reset moment
                        # (TODO: Phase 4E probes the site to narrow it down).
                        self.db.end_site_block('cf_ban')
                        self._ban_end_checked = True
                except SiteBlockedError as e:
                    # Per-IP ban: other identities would be banned too, so no
                    # rotation and no retry. The chapter stays as it was
                    # (NOT 'failed'), so the next run picks it up again.
                    self._blocked = e.info
                    self.log_event(self.failure_log, f"{log_tag}{chapter['chapter_url']} | {e}")
                    print(f"{Fore.RED}{e} — stopping the download.")
                except AccessLimitError:
                    label = self._identities[self._identity_idx]['label']
                    self.log_event(self.failure_log,
                                   f"{log_tag}{chapter['chapter_url']} | ACCESS LIMIT ({label})")
                    print(f"{Fore.YELLOW}Access limit reached for {label}.")
                    if self._next_identity():
                        continue
                    if self._wait_for_limit_reset():
                        self._use_identity(0)
                        continue
                    # Stop only if the user did not cancel (cancel is handled below).
                    self._limit_reached = not self._cancel_flag
                except Exception as e:
                    self.log_event(self.failure_log, f"{log_tag}{chapter['chapter_url']} | Error: {e}")
                    self.db.update_chapter_status(chapter_id=chapter['id'], status='failed',
                                                  error_message=str(e))
                    self._fail_count += 1
                    print(f"{Fore.RED}Failed: {chapter['chapter_title']} | Error: {e}")
                break

            if self._limit_reached:
                print(f"{Fore.YELLOW}Every access identity is limited — stopping.")
                self.log_event(self.success_log, f"{log_tag}ACCESS LIMIT REACHED — stopped")
                break
            if self._blocked:
                self.log_event(self.success_log, f"{log_tag}IP BANNED BY CLOUDFLARE — stopped")
                break

            # Be gentle with the server; no pause after the last chapter.
            if index < len(chapters):
                # `*BETWEEN_CHAPTER_PAUSE` unpacks the tuple into two arguments.
                time.sleep(random.randint(*BETWEEN_CHAPTER_PAUSE))

        # `or self._cancel_flag`: a cancel during the limit wait on the LAST
        # chapter never reaches the check at the top of the loop.
        return self._success_count, self._fail_count, cancelled or self._cancel_flag

    def _count_status(self, status: str) -> int:
        """Count this book's chapters with the given status (fresh from the DB)."""
        return sum(1 for c in self.db.get_chapters_by_book(self.book_id)
                   if c['download_status'] == status)

    def _finish(self, new_status: str | None, started: float, total: int):
        """Write the final book status + counts, log the run, print a summary.

        Args:
            new_status: final download_status, or None to leave it unchanged.
            started: time.time() when the batch started.
            total: number of chapters attempted in this run.
        """
        self.db.update_book_status(book_id=self.book_id, download_status=new_status,
                                   downloaded_chapters=self._count_status('completed'))
        if new_status:
            self.db.log_request(
                "book_download",
                "success" if new_status in ("completed", "completed_with_errors") else "failed",
                session_type=self.session_type, domain=self.domain_host,
                book_id=self.book_id, detail=new_status,
            )
        self._print_summary(self._success_count, self._fail_count, total, time.time() - started)

    # ------------------------------------------------------------------
    # Run modes (called by the module-level helpers below)
    # ------------------------------------------------------------------

    def run(self, max_chapters: int = None):
        """Download all PENDING chapters into the DB.

        Args:
            max_chapters: process at most this many chapters in this session
                (rate limiting). None = no limit. If more remain, the book
                status becomes 'paused'.
        """
        if not self.chapters:
            print(f"{Fore.RED}No chapters to process for '{self.book_name}'. Extract chapters first.")
            return

        # Only 'pending' chapters (failed ones need Re-download).
        chapters_to_process = [c for c in self.chapters if c['download_status'] == 'pending']
        if not chapters_to_process:
            print(f"{Fore.GREEN}All chapters already downloaded for '{self.book_name}'!")
            return

        print(f"📚 Found {len(self.chapters)} total chapters. "
              f"{len(chapters_to_process)} pending.")

        limited = bool(max_chapters) and len(chapters_to_process) > max_chapters
        if limited:
            chapters_to_process = chapters_to_process[:max_chapters]  # slice: first N items
            print(f"🔢 Session limited to {max_chapters} chapters.")

        with self._job():
            self.db.update_book_status(book_id=self.book_id, download_status='in_progress')
            self.log_event(self.success_log, "RESUMING/STARTING SESSION")
            started = time.time()
            success, fail, cancelled = self._process_batch(chapters_to_process)

            if cancelled:
                new_status = 'cancelled'
            elif limited or self._limit_reached or self._blocked:
                # Unfinished chapters stay 'pending'; Download resumes from them.
                new_status = 'paused'
            elif fail == 0:
                new_status = 'completed'
            elif success == 0:
                new_status = 'failed'
            else:
                new_status = 'completed_with_errors'
            self._finish(new_status, started, len(chapters_to_process))

    def run_redownload(self, all_chapters: bool = False, count: int = None,
                       start_order: int = None, end_order: int = None):
        """Re-download chapters, overwriting their stored content in the DB.

        Selection (first match wins):
            count=N           → the first N chapters (by order)
            start/end_order   → chapters whose chapter_order is in [start, end]
            all_chapters=True → every chapter
            otherwise         → only 'failed' chapters

        The book status is only changed if the whole book ends up complete;
        a partial re-download keeps the previous status.
        """
        if not self.chapters:
            print(f"{Fore.RED}No chapters found for '{self.book_name}'")
            return

        if count is not None and count > 0:
            chapters_to_process = list(self.chapters[:count])
            label = f"first {count}"
        elif start_order is not None or end_order is not None:
            lo = start_order or 0
            hi = end_order or 10**9  # 10**9 = "no upper bound"
            # Chained comparison `lo <= x <= hi` = `lo <= x and x <= hi`.
            chapters_to_process = [c for c in self.chapters if lo <= c['chapter_order'] <= hi]
            label = f"order {lo}-{hi}"
        elif all_chapters:
            chapters_to_process = list(self.chapters)
            label = "all"
        else:
            chapters_to_process = [c for c in self.chapters if c['download_status'] == 'failed']
            label = "failed"

        if not chapters_to_process:
            print(f"{Fore.GREEN}No {label} chapters to re-download.")
            return

        print(f"{Fore.YELLOW}Re-downloading {len(chapters_to_process)} {label} chapter(s) of '{self.book_name}'")
        with self._job():
            # Remember the status so a partial re-download doesn't mislabel the book.
            pre_status = self.book.get('download_status')
            self.db.update_book_status(book_id=self.book_id, download_status='in_progress')
            started = time.time()
            _, fail, cancelled = self._process_batch(chapters_to_process, log_tag="[REDOWNLOAD] ")

            # `_` is the conventional name for a value we don't need.
            remaining = self._count_status('pending') + self._count_status('failed')
            if cancelled:
                new_status = 'cancelled'
            elif not remaining:
                new_status = 'completed' if fail == 0 else 'completed_with_errors'
            else:
                new_status = pre_status or 'pending'
            self._finish(new_status, started, len(chapters_to_process))

    def run_single(self, chapter_id: int):
        """Download one chapter (from the chapter table's ⬇ button) into the DB.

        The book's download_status is left unchanged; only the downloaded count is refreshed.
        """
        # next(generator, default) returns the first match, or None if nothing matches.
        chapter = next((c for c in self.chapters if c['id'] == chapter_id), None)
        if not chapter:
            print(f"{Fore.RED}Chapter id={chapter_id} not found for book '{self.book_name}'")
            return

        with self._job():
            started = time.time()
            success, _, _ = self._process_batch([chapter], log_tag="[SINGLE] ")
            self.db.log_request("book_download", "success" if success else "failed",
                                session_type=self.session_type, domain=self.domain_host,
                                book_id=self.book_id, chapter_id=chapter_id,
                                detail="completed" if success else "failed")
            self._finish(None, started, 1)

    def _print_summary(self, success: int, fail: int, total: int, duration: float):
        """Print a run summary to the console."""
        print("\n" + "=" * 50)
        print("DOWNLOAD SESSION SUMMARY")
        print("=" * 50)
        print(f"{Fore.GREEN}Succeeded: {success}/{total}")
        print(f"{Fore.RED}Failed: {fail}/{total}")
        print(f"{Fore.CYAN}Duration: {duration:.2f} s")  # :.2f = 2 decimal places
        print(f"{Fore.YELLOW}Book: {self.book_name}")


# ---------------------------------------------------------------------------
# Module-level helpers used by the API (each runs inside a background thread)
# ---------------------------------------------------------------------------

def download_book(book_id: int, max_chapters: int = None) -> "TruyenWikiDownloader":
    """Download the pending chapters of a book (see TruyenWikiDownloader.run).

    Returns:
        The finished downloader, so the queue can read how the job ended
        (`_blocked`, `_limit_reached`, `_cancel_flag`, `_success_count`, ...).
        The quotes around the return type are a "forward reference" (allowed
        even where the name is not defined yet).
    """
    dl = TruyenWikiDownloader(book_id)
    dl.run(max_chapters=max_chapters)
    return dl


def redownload_book(book_id: int, all_chapters: bool = False,
                    count: int = None, start_order: int = None,
                    end_order: int = None) -> "TruyenWikiDownloader":
    """Re-download chapters into the DB (see run_redownload for the selection rules).

    Returns: the finished downloader (see download_book).
    """
    dl = TruyenWikiDownloader(book_id)
    dl.run_redownload(all_chapters=all_chapters, count=count,
                      start_order=start_order, end_order=end_order)
    return dl


def download_single_chapter(book_id: int, chapter_id: int) -> "TruyenWikiDownloader":
    """Download one chapter into the DB. Returns: the finished downloader (see download_book)."""
    dl = TruyenWikiDownloader(book_id)
    dl.run_single(chapter_id)
    return dl
