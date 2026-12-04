"""
Download-queue endpoints (Phase 4B). Mounted in main.py under ``/api/queue``.

Items are ADDED by the book endpoints (download, redownload, single chapter,
update-full in api/books.py); this router lists and manages them. All the
logic lives in services/download_queue.py — these are thin wrappers.
Plain `def` endpoints (FastAPI runs them in its thread pool; sqlite inside).
"""
import json

from fastapi import APIRouter, HTTPException

from app.database import get_database
from app.services import download_queue
from app.services.downloader import get_download_progress

router = APIRouter()
db = get_database()


@router.get("/")
def get_queue():
    """GET /api/queue -- the queue for the Queue page.

    Response: ``{"paused", "pause_reason", "wait_kind" ('' | 'cf_ban' | 'quota'),
    "next_check_at", "estimates": {"cf_ban"|"quota": {"time": "HH:MM",
    "samples"} | None}, "frequent_bans": bool, "block_events": [...20 newest],
    "items": [...]}`` (queue-wide fields from download_queue.queue_state).
    items = running first, then queued (in run order), then the 50 most
    recently finished. Each item has the download_queue columns, plus
    ``book_title``, ``params`` decoded to a dict, ``queue_position`` (queued
    only, 1 = next) and ``progress`` (running only: the downloader's live
    counters, or None while update-full is still extracting).
    """
    items = db.list_queue()
    pos = 0
    for item in items:
        item['params'] = json.loads(item['params'] or '{}')
        if item['status'] == 'queued':
            pos += 1  # list_queue returns queued items in run order
            item['queue_position'] = pos
        item['progress'] = get_download_progress(item['book_id']) if item['status'] == 'running' else None
    # `{**a, "k": v}` = copy of dict a plus one more key.
    return {**download_queue.queue_state(), "items": items}


@router.post("/{item_id}/cancel")
def cancel_item(item_id: int):
    """POST /api/queue/{id}/cancel -- queued: removed from the run order;
    running: stops after the current chapter. 404 if not queued/running."""
    if not download_queue.cancel_item(item_id):
        raise HTTPException(status_code=404, detail="No queued or running item with this id.")
    return {"message": "Cancellation requested."}


@router.post("/{item_id}/move")
def move_item(item_id: int, to: str):
    """POST /api/queue/{id}/move?to=top|up|down -- reorder a queued item.
    400 if it is not queued, `to` is unknown, or it is already at that end."""
    if not download_queue.move_item(item_id, to):
        raise HTTPException(status_code=400, detail="Cannot move this item.")
    return {"message": "Moved."}


@router.post("/{item_id}/retry")
def retry_item(item_id: int):
    """POST /api/queue/{id}/retry -- queue a finished item again (new item at
    the end; the old one stays as history). 409 if not finished / book busy."""
    item = download_queue.retry_item(item_id)
    if not item:
        raise HTTPException(status_code=409, detail="Item is not finished, or the book is already queued/downloading.")
    return {"message": "Queued again.", "queue_item_id": item['id']}


@router.delete("/{item_id}")
def delete_item(item_id: int):
    """DELETE /api/queue/{id} -- remove a non-running item. 409 if running or missing."""
    if not download_queue.delete_item(item_id):
        raise HTTPException(status_code=409, detail="Item is running or does not exist.")
    return {"message": "Removed."}


@router.post("/clear-finished")
def clear_finished():
    """POST /api/queue/clear-finished -- delete every done/failed/cancelled item."""
    return {"message": f"Removed {db.clear_finished_queue()} finished item(s)."}


@router.post("/pause")
def pause_queue():
    """POST /api/queue/pause -- start no new items (the running one continues)."""
    download_queue.pause()
    return {"message": "Queue paused."}


@router.post("/resume")
def resume_queue():
    """POST /api/queue/resume -- start taking items now (also ends an automatic ban / daily-limit wait)."""
    download_queue.resume()
    return {"message": "Queue resumed."}
