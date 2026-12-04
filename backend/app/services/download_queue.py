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
TODO: Phase 4E — resume automatically when the ban/quota resets (now: Resume button).
"""

import json
import threading
from datetime import datetime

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


def pause(reason: str = 'Paused by user'):
    """Stop starting new items. The running item (if any) continues.

    Side effects: writes settings `queue_paused` and `queue_pause_reason`.
    """
    db = get_database()
    db.update_setting('queue_paused', '1')
    db.update_setting('queue_pause_reason', reason)


def resume():
    """Start taking items again and wake the worker at once."""
    db = get_database()
    db.update_setting('queue_paused', '0')
    db.update_setting('queue_pause_reason', '')
    _wake.set()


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
        back at the head and pause the queue: ban or every identity limited).
    """
    if _running.get('cancel') or (dl and dl._cancel_flag):
        # Server shutdown cancels the running job too: keep it for after restart.
        return ('requeue', 'Interrupted by server shutdown') if _stopping else ('cancelled', 'Cancelled')
    if dl is None:
        return 'done', 'Nothing new to download'
    if dl._blocked:
        return 'requeue', f"IP banned by Cloudflare (error {dl._blocked.get('code')})"
    if dl._limit_reached:
        # The downloader already tried every identity (guest → accounts) first.
        return 'requeue', 'Every access identity hit the daily chapter limit'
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
        if status == 'requeue':
            # Back to 'queued' with its old position → stays at the head.
            # TODO: Phase 4E — a redownload range/count re-runs from its start.
            db.update_queue_item(item['id'], status='queued', started_at=None, message=message)
            if not _stopping:
                pause(message)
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
