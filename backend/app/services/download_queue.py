"""
Download queue (Phase 4B) — chapter downloads run ONE AT A TIME, in order.

Why: the book site limits requests per IP, so two books downloading at once
would double the request rate (Cloudflare ban risk). Instead every chapter
download action (download, redownload, single chapter, update-full) is put in
the queue, and a single background "worker" thread runs the items one after
another. If the queue is idle, a new item starts at once (same feel as before).

Where things live:
  - The queue itself is the `download_queue` DB table (see database.py), NOT
    an in-memory `queue.Queue`. A `queue.Queue` is lost when the server
    restarts; the table survives, so a queue set up in the evening still runs
    after a restart. (DB = source of truth, as everywhere in this app.)
  - Each job still registers/unregisters itself in downloader._active_downloads
    via `_job()` exactly as before; a QUEUED item is not in that registry.

Threading concepts used here (stdlib `threading` only):
  - Daemon thread: `threading.Thread(..., daemon=True)`. Python does not wait
    for daemon threads when the process exits, so the endless worker loop
    never blocks server shutdown. (Anything it was doing is simply cut off —
    a 'running' row left behind is put back to 'queued' on the next start.)
  - Event: `threading.Event` is a thread-safe on/off flag. The worker calls
    `_wake.wait(timeout)` to sleep until another thread calls `_wake.set()`
    (enqueue, resume) OR the timeout passes. Cheaper and faster than polling
    the DB every second.
  - Lock: `threading.Lock` lets only one thread at a time run the code inside
    `with _lock:`. Used so "is this book already queued? → insert" cannot be
    interleaved by two quick clicks (both would see "not queued" and insert),
    and so a queued item cannot be cancelled while the worker is taking it.

Item status: queued → running → done | failed | cancelled. An item whose job
was stopped by a Cloudflare ban or by every identity hitting the daily limit
goes BACK to 'queued' (keeps its place at the head) and the queue is PAUSED,
because the next book would be blocked the same way.

Auto-resume (Phase 4E): such a pause is a "wait" (setting `queue_wait_kind` =
'cf_ban' or 'quota', `queue_next_check_at` = when to look again). The worker
checks at that time:
  - cf_ban: one plain HTTP request to the site's home page (no Chrome). Still
    the ban page → record it, schedule the next check. Anything else → the
    ban is over: close the episode and resume.
  - quota: no cheap check exists (it needs a chapter fetch per identity), so
    the queue simply resumes and the job tries again (identities are rotated
    again; if all are still limited the queue waits again).
Each episode is logged in `site_block_events`; estimate_reset() learns the
usual reset time of day from them, and next_check_time() checks more often
around that time (so the logged reset window gets narrow).
All of this is stored in settings/DB, so a wait continues after a restart.
"""

import json
import threading
from datetime import datetime, timedelta
from statistics import median

import requests

from app.config import TRUYENWIKI, get_user_agent
from app.database import get_database
from app.services import downloader
from app.services.extractor import ChapterListExtractor

# Allowed actions and the keyword arguments each one accepts (stored as JSON).
ACTIONS = {
    'download': ('max_chapters',),
    'redownload': ('all_chapters', 'count', 'start_order', 'end_order'),
    'single': ('chapter_id',),
    'update_full': ('max_chapters',),
}

# The worker re-checks the DB at least this often even without a wake-up
# (safety net, e.g. after a DB error). Seconds.
IDLE_RECHECK_SECONDS = 30

# Auto-resume timing (minutes). The regular gap between checks comes from
# settings: `block_probe_minutes` (cf_ban, default 30) and
# `access_limit_wait_minutes` (quota, default 60). Around the estimated reset
# time (from WINDOW_BEFORE before it to WINDOW_AFTER after it) the queue
# checks every FAST_CHECK minutes instead.
WINDOW_BEFORE = 30
WINDOW_AFTER = 60
FAST_CHECK = {'cf_ban': 5, 'quota': 15}  # quota retries cost real chapter requests → slower
# A reset window wider than this is not used for the estimate (e.g. an
# episode only closed days later by the next manual download). Minutes.
MAX_SAMPLE_WINDOW = 120
# Two or more bans within this many days → advise a slower download.
FREQUENT_BAN_DAYS = 7
TIME_FMT = "%Y-%m-%d %H:%M:%S"

_lock = threading.Lock()
_wake = threading.Event()
# The item the worker is running now: {'item_id', 'book_id', 'cancel'}; {} = idle.
# Written by the worker, read by API threads (simple dict reads/writes are atomic
# enough for a flag and two ids).
_running = {}
_worker = None        # the Thread object once started
_stopping = False     # set on server shutdown: take no new items, requeue the running one


def _now() -> str:
    """Local time as 'YYYY-MM-DD HH:MM:SS' (same format as the other tables)."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(message: str):
    """print() that can never raise.

    A console that cannot encode a character (e.g. Vietnamese text or an
    emoji on a cp1252 pipe) makes print() raise UnicodeEncodeError. In the
    worker thread that exception would kill the ONLY worker and the queue
    would stop until restart, so fall back to an ASCII copy ('?' for the rest).
    """
    try:
        print(message)
    except UnicodeEncodeError:
        print(message.encode('ascii', 'replace').decode('ascii'))


# ---------------------------------------------------------------------------
# Pause / resume (stored in settings so a pause survives a restart)
# ---------------------------------------------------------------------------

def is_paused() -> bool:
    """True while the queue is paused (setting `queue_paused` = '1')."""
    return get_database().get_setting('queue_paused') == '1'


def pause(reason: str = 'Paused by user', wait_kind: str = '', next_check: datetime = None):
    """Stop starting new items. The running item (if any) continues.

    Args:
        reason: shown on the Queue page.
        wait_kind: '' = manual pause (stays until Resume); 'cf_ban' / 'quota'
            = automatic wait, the worker checks again at `next_check`.
        next_check: when to check (only with a wait_kind).

    Side effects: writes settings `queue_paused`, `queue_pause_reason`,
    `queue_wait_kind`, `queue_next_check_at`.
    """
    db = get_database()
    db.update_setting('queue_paused', '1')
    db.update_setting('queue_pause_reason', reason)
    db.update_setting('queue_wait_kind', wait_kind)
    db.update_setting('queue_next_check_at', next_check.strftime(TIME_FMT) if next_check else '')


def resume():
    """Start taking items again (also ends an automatic wait) and wake the worker."""
    db = get_database()
    db.update_setting('queue_paused', '0')
    db.update_setting('queue_pause_reason', '')
    db.update_setting('queue_wait_kind', '')
    db.update_setting('queue_next_check_at', '')
    _wake.set()


def queue_state() -> dict:
    """Queue-wide state for GET /api/queue.

    Returns:
        {'paused', 'pause_reason', 'wait_kind' ('' | 'cf_ban' | 'quota'),
         'next_check_at' (str or ''), 'estimates': {kind: {'time': 'HH:MM',
         'samples': n} or None}, 'frequent_bans': bool, 'block_events': [...]}.
    """
    db = get_database()
    events = db.get_block_events(limit=200)
    estimates = {}
    for kind in ('cf_ban', 'quota'):
        est = estimate_reset([e for e in events if e['kind'] == kind])
        # divmod(a, b) = (a // b, a % b): minutes of the day → hours, minutes.
        estimates[kind] = {'time': '%02d:%02d' % divmod(est[0], 60), 'samples': est[1]} if est else None
    week_ago = (datetime.now() - timedelta(days=FREQUENT_BAN_DAYS)).strftime(TIME_FMT)
    recent_bans = sum(1 for e in events if e['kind'] == 'cf_ban' and e['started_at'] >= week_ago)
    return {
        'paused': is_paused(),
        'pause_reason': db.get_setting('queue_pause_reason') or '',
        'wait_kind': db.get_setting('queue_wait_kind') or '',
        'next_check_at': db.get_setting('queue_next_check_at') or '',
        'estimates': estimates,
        'frequent_bans': recent_bans >= 2,
        'block_events': events[:20],
    }


# ---------------------------------------------------------------------------
# Reset-time learning + check schedule (pure functions, tested in tests/)
# ---------------------------------------------------------------------------

def estimate_reset(events: list) -> tuple | None:
    """Estimate the usual time of day when a block ends.

    The real reset of an episode lies between `last_seen_at` (still blocked)
    and `ended_at` (working again); we take the middle of that window.

    Args:
        events: site_block_events rows (dicts) of ONE kind.

    Returns:
        (minutes_since_midnight, samples) — the median over the usable
        episodes (ended, window <= MAX_SAMPLE_WINDOW) — or None without data.

    ponytail: plain median of time-of-day, wrong if resets straddle midnight
    (23:50 and 00:10 → noon). Use a circular mean if that ever happens.
    """
    mids = []
    for e in events:
        if not e.get('ended_at'):
            continue
        seen = datetime.strptime(e['last_seen_at'], TIME_FMT)
        ended = datetime.strptime(e['ended_at'], TIME_FMT)
        if timedelta(0) <= ended - seen <= timedelta(minutes=MAX_SAMPLE_WINDOW):
            mid = seen + (ended - seen) / 2
            mids.append(mid.hour * 60 + mid.minute)
    if not mids:
        return None
    return int(median(mids)), len(mids)


def next_check_time(now: datetime, estimate: int | None, interval_min: float, fast_min: float) -> datetime:
    """When to check a block again.

    Args:
        now: current time.
        estimate: usual reset time (minutes since midnight) or None.
        interval_min: normal gap between checks.
        fast_min: gap inside the window around the estimate.

    Returns:
        now + interval_min without an estimate. With one: now + fast_min while
        inside [estimate - WINDOW_BEFORE, estimate + WINDOW_AFTER]; otherwise
        the earlier of now + interval_min and the start of the next window.
    """
    regular = now + timedelta(minutes=interval_min)
    if estimate is None:
        return regular
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight + timedelta(minutes=estimate - WINDOW_BEFORE)
    # Today's window is already over → the next one is tomorrow.
    if now >= start + timedelta(minutes=WINDOW_BEFORE + WINDOW_AFTER):
        start += timedelta(days=1)
    if start <= now:
        return now + timedelta(minutes=fast_min)
    return min(regular, start)


def _schedule(kind: str) -> datetime:
    """Next check time for a wait of `kind`, from the settings + the learned estimate."""
    db = get_database()
    if kind == 'cf_ban':
        interval = float(db.get_setting('block_probe_minutes') or '30')
    else:
        interval = float(db.get_setting('access_limit_wait_minutes') or '60')
    est = estimate_reset(db.get_block_events(kind=kind, limit=200))
    return next_check_time(datetime.now(), est[0] if est else None, interval, FAST_CHECK[kind])


def _probe_site() -> bool | None:
    """Is the book site still showing us the Cloudflare ban page?

    One plain HTTP GET of the home page (no Chrome, a few KB). Logged in
    request_logs as request_type 'probe'.

    Returns:
        False = still banned; True = got a page that is NOT the ban page;
        None = no answer (network error) → unknown, check again later.

    Why "not the ban page" counts as OK even for other statuses: plain
    `requests` may get a Cloudflare JS challenge ("Just a moment…") although
    the IP is fine, and that must not keep the queue waiting forever. If the
    IP is in fact still banned, the next chapter (in Chrome) hits the ban
    page and the queue simply waits again.
    """
    db = get_database()
    url = TRUYENWIKI['book_domain']
    try:
        r = requests.get(url, headers={'User-Agent': get_user_agent()}, timeout=20)
    except requests.RequestException as e:
        db.log_request('probe', 'failed', session_type='non_session', url=url, error=str(e))
        return None
    info = downloader.detect_site_block(r.text)
    db.log_request('probe', 'blocked' if info else 'success', session_type='non_session',
                   url=url, detail=f"HTTP {r.status_code}")
    if info:
        db.record_site_block('cf_ban', code=info['code'], ray_id=info['ray_id'], ip=info['ip'])
        return False
    return True


def _check_wait():
    """Worker step: if an automatic wait is due, check whether it is over.

    Side effects: may probe the site, write block episodes, resume the
    queue or move `queue_next_check_at` forward.
    """
    db = get_database()
    kind = db.get_setting('queue_wait_kind') or ''
    due = db.get_setting('queue_next_check_at') or ''
    # String comparison works because the format is fixed-width YYYY-MM-DD HH:MM:SS.
    if not kind or not is_paused() or (due and due > _now()):
        return
    if kind == 'quota':
        _log("Queue: daily-limit wait over - retrying (identities are rotated again)")
        resume()
        return
    ok = _probe_site()
    if ok:
        db.end_site_block('cf_ban')
        _log("Queue: the site answers again - ban over, resuming")
        resume()
    else:
        nxt = _schedule('cf_ban')
        db.update_setting('queue_next_check_at', nxt.strftime(TIME_FMT))
        _log(f"Queue: still banned{' (no answer)' if ok is None else ''} - next check {nxt:%H:%M}")


# ---------------------------------------------------------------------------
# Queue operations (called from API request threads)
# ---------------------------------------------------------------------------

def enqueue(book_id: int, action: str, params: dict = None) -> dict | None:
    """Add a job for a book at the end of the queue.

    Args:
        book_id: the book (the caller has checked it exists).
        action: a key of ACTIONS.
        params: keyword arguments for the action; unknown keys are dropped,
            None values are dropped (= use the default).

    Returns:
        The new queue item (dict), or None if the book already has a queued /
        running item or a download is active for it (caller answers 409).

    Raises:
        ValueError: unknown action.

    Side effects: INSERT into download_queue; wakes the worker.
    """
    if action not in ACTIONS:
        raise ValueError(f"Unknown queue action: {action}")
    clean = {k: v for k, v in (params or {}).items() if k in ACTIONS[action] and v is not None}
    db = get_database()
    with _lock:
        if db.open_queue_item_for_book(book_id) or downloader.is_download_active(book_id):
            return None
        item_id = db.add_queue_item(book_id, action, json.dumps(clean))
    _wake.set()
    return db.get_queue_item(item_id)


def queue_info(book_id: int) -> dict:
    """Queue state of one book, merged into GET /books/{id}/progress.

    Returns:
        {'queue_item_id', 'queue_status' ('queued'|'running'|None),
         'queue_position' (1 = runs next; None unless queued)}.
    """
    db = get_database()
    item = db.open_queue_item_for_book(book_id)
    if not item:
        return {'queue_item_id': None, 'queue_status': None, 'queue_position': None}
    return {'queue_item_id': item['id'], 'queue_status': item['status'],
            'queue_position': db.queue_position(item) if item['status'] == 'queued' else None}


def cancel_item(item_id: int) -> bool:
    """Cancel a queue item.

    Queued → marked 'cancelled' (the worker never starts it).
    Running → cooperative cancel: the downloader stops after the current
    chapter (downloader.cancel_download); update-full also stops before its
    download step. The worker then marks it 'cancelled'.

    Returns:
        True if something was cancelled, False if the item does not exist or
        is already finished.
    """
    db = get_database()
    with _lock:  # the worker cannot take this item while we look at it
        item = db.get_queue_item(item_id)
        if not item:
            return False
        if item['status'] == 'queued':
            db.update_queue_item(item_id, status='cancelled', finished_at=_now(),
                                 message='Cancelled before start')
            return True
    if item['status'] == 'running':
        if _running.get('item_id') == item_id:
            _running['cancel'] = True
        downloader.cancel_download(item['book_id'])
        return True
    return False


def cancel_for_book(book_id: int) -> bool:
    """Cancel the book's queued/running queue item, if any. Returns True if one was cancelled."""
    item = get_database().open_queue_item_for_book(book_id)
    return cancel_item(item['id']) if item else False


def move_item(item_id: int, to: str) -> bool:
    """Reorder a QUEUED item.

    Args:
        to: 'top' (runs next), 'up' or 'down' (swap with the neighbour).

    Returns:
        True if the order changed; False for a non-queued item, an unknown
        `to`, or an item already at that end.
    """
    db = get_database()
    with _lock:
        queued = [i for i in db.list_queue() if i['status'] == 'queued']
        # next(..., None): index of our item in the list, or None if not queued.
        idx = next((n for n, i in enumerate(queued) if i['id'] == item_id), None)
        if idx is None:
            return False
        if to == 'top' and idx > 0:
            db.update_queue_item(item_id, position=queued[0]['position'] - 1)
            return True
        # Neighbour index: one before (up) or one after (down).
        other = {'up': idx - 1, 'down': idx + 1}.get(to)
        if other is None or not 0 <= other < len(queued):
            return False
        a, b = queued[idx], queued[other]
        db.update_queue_item(a['id'], position=b['position'])
        db.update_queue_item(b['id'], position=a['position'])
        return True


def retry_item(item_id: int) -> dict | None:
    """Queue a finished (failed/cancelled/done) item again as a NEW item at the end.

    The old row stays as history. Returns the new item, or None if the item
    is not finished or the book is busy.
    """
    item = get_database().get_queue_item(item_id)
    if not item or item['status'] in ('queued', 'running'):
        return None
    return enqueue(item['book_id'], item['action'], json.loads(item['params']))


def delete_item(item_id: int) -> bool:
    """Delete a queue row that is not running. Returns False for a running/missing item."""
    db = get_database()
    with _lock:
        item = db.get_queue_item(item_id)
        if not item or item['status'] == 'running':
            return False
        db.delete_queue_item(item_id)
        return True


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def update_full(book_id: int, max_chapters: int = None):
    """One-click update: re-scrape book info, extract new chapters, download them.

    (Moved here from api/books.py so the queue worker can run it.)
    Steps, cheapest checks first:
      1. scrape the book page and save info/tags/cover;
      2. if the site's latest chapter URL is already in our chapters table → stop;
      3. otherwise scrape the chapter list, appending only unknown chapters;
      4. close that Chrome, then download what was added (limited to max_chapters),
         unless the queue item was cancelled meanwhile.

    Returns:
        The finished downloader (see downloader.download_book), or None when
        there was nothing new to download / it was cancelled before step 4.

    Raises:
        ValueError: book not found. RuntimeError: book info could not be
        scraped, or the chapter list failed with nothing added.
    """
    db = get_database()
    book = db.get_book(book_id)
    if not book:
        raise ValueError(f"Book id={book_id} not found")
    extractor = ChapterListExtractor()
    added = 0  # defined before the try so step 4 can read it after an early return
    try:
        # Step 1: book info (one page load)
        info = extractor.scrape_book_info(book['book_url'])
        if not info or not info.get('last_chapter_url'):
            raise RuntimeError("Could not scrape book info")
        extractor.save_book_info(book_id, book['seo_title_basic'], info)

        # Step 2: is their latest chapter already in OUR chapters table?
        row = db._get_connection().execute(
            "SELECT 1 FROM chapters WHERE book_id = ? AND chapter_url = ? LIMIT 1",
            (book_id, info['last_chapter_url'])).fetchone()
        if row:
            _log(f"No new chapters for {book['title']} (latest chapter already in DB)")
            return None  # `return` inside try still runs the finally block

        # Step 3: extract the list; each page's new chapters are saved as read.
        added, ok = extractor.extract_chapter_list(book['book_url'], book_id)
        if not ok:
            if not added:
                raise RuntimeError("Chapter list extraction failed")
            _log(f"Chapter list incomplete for {book['title']} ({added} new saved)")
    finally:
        # Close the extractor's Chrome before the downloader opens its own.
        extractor.close()

    # Step 4: download the new chapters (skip if the user cancelled meanwhile).
    if added and not _running.get('cancel'):
        return downloader.download_book(book_id, max_chapters=max_chapters)
    return None


def _call_action(item: dict):
    """Run the item's action. Returns the finished downloader, or None."""
    book_id = item['book_id']
    params = json.loads(item['params'])
    action = item['action']
    # `**params` passes the dict as keyword arguments (max_chapters=..., ...).
    if action == 'download':
        return downloader.download_book(book_id, **params)
    if action == 'redownload':
        return downloader.redownload_book(book_id, **params)
    if action == 'single':
        return downloader.download_single_chapter(book_id, **params)
    if action == 'update_full':
        return update_full(book_id, **params)
    raise ValueError(f"Unknown queue action: {action}")


def _outcome(dl) -> tuple:
    """Turn a finished job into (status, message).

    Returns:
        status: 'done' | 'failed' | 'cancelled' | 'requeue' ('requeue' = put
        back at the head) or 'cf_ban' / 'quota' (put back at the head AND
        wait for that block to end).
    """
    if _running.get('cancel') or (dl and dl._cancel_flag):
        # Server shutdown cancels the running job too: keep it for after restart.
        return ('requeue', 'Interrupted by server shutdown') if _stopping else ('cancelled', 'Cancelled')
    if dl is None:
        return 'done', 'Nothing new to download'
    if dl._blocked:
        return 'cf_ban', f"IP banned by Cloudflare (error {dl._blocked.get('code')})"
    if dl._limit_reached:
        # The downloader already tried every identity (guest → accounts) first.
        return 'quota', 'Every access identity hit the daily chapter limit'
    msg = f"{dl._success_count} downloaded, {dl._fail_count} failed"
    return ('failed' if dl._fail_count and not dl._success_count else 'done'), msg


# ---------------------------------------------------------------------------
# Worker thread
# ---------------------------------------------------------------------------

def _take_next() -> dict | None:
    """Claim the next queued item (mark it running), or None if paused/empty/stopping."""
    if _stopping or is_paused():
        return None
    db = get_database()
    with _lock:  # so cancel_item cannot cancel it half-way through the claim
        item = db.next_queued_item()
        if item:
            db.update_queue_item(item['id'], status='running', started_at=_now(), message=None)
            # dict.clear() + update() mutate the same dict object other threads read.
            _running.clear()
            _running.update(item_id=item['id'], book_id=item['book_id'], cancel=False)
    return item


def _run_item(item: dict):
    """Run one claimed item and record how it ended. Never raises."""
    db = get_database()
    _log(f"Queue: starting #{item['id']} {item['action']} for book {item['book_id']}")
    try:
        status, message = _outcome(_call_action(item))
    except Exception as e:  # e.g. book deleted, a download already running, scrape failed
        status, message = 'failed', str(e)
    try:
        if status in ('requeue', 'cf_ban', 'quota'):
            # Back to 'queued' with its old position → stays at the head.
            # TODO: a redownload range/count re-runs from its start (chapters
            # already re-downloaded are fetched again); store progress if it matters.
            db.update_queue_item(item['id'], status='queued', started_at=None, message=message)
            if status != 'requeue' and not _stopping:
                if status == 'quota':
                    db.record_site_block('quota')  # (a ban was recorded by the downloader)
                nxt = _schedule(status)
                pause(f"{message} - next check {nxt:%H:%M}", wait_kind=status, next_check=nxt)
        else:
            db.update_queue_item(item['id'], status=status, message=message, finished_at=_now())
        _log(f"Queue: #{item['id']} -> {status}: {message}")
    finally:
        _running.clear()


def _loop():
    """Worker body: forever take the next item and run it; sleep when idle.

    `_wake.clear()` comes BEFORE the DB check: an enqueue that happens after
    the check calls `_wake.set()`, so the following `wait()` returns at once
    and that item is not missed.
    """
    while True:
        _wake.clear()
        try:
            _check_wait()  # ends an automatic ban/limit wait when it is over
            item = _take_next()
            if item:
                _run_item(item)
                continue  # look for the next one right away
        except Exception as e:  # a DB error must not kill the only worker thread
            _log(f"Queue worker error: {e}")
        _wake.wait(IDLE_RECHECK_SECONDS)


def start_worker():
    """Start the single worker thread (called once from main.py startup).

    Side effects: items left 'running' by a crash/restart go back to 'queued'
    (they keep their place, so they run first); starts a daemon thread.
    """
    global _worker  # `global` lets this function rebind the module-level name
    if _worker:
        return
    get_database().requeue_running_items()
    _worker = threading.Thread(target=_loop, name='download-queue', daemon=True)
    _worker.start()


def stop():
    """Server shutdown: take no new items; the running job is put back to
    'queued' when it ends (main.py then cancels it via cancel_all_downloads)."""
    global _stopping
    _stopping = True
