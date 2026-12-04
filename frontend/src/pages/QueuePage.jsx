import React, { useState, useEffect, useCallback } from 'react';
import { queueApi, errMsg } from '../api';
import { POLL_MS, queueStatusColors, QUEUE_ACTION_LABELS } from '../constants';
import Layout from '../components/Layout';

/** Small button look used in the table rows. */
const ROW_BTN = 'text-xs px-2 py-1 rounded border transition disabled:opacity-40';

/**
 * One-line description of a queue item's parameters, e.g. "chapters 10–50".
 * Mirrors the selection rules of the backend (redownload: count > range > all > failed).
 * @param {{action: string, params: object}} item
 * @returns {string}
 */
const describeParams = ({ action, params }) => {
  const p = params || {};
  if (action === 'redownload') {
    if (p.count) return `first ${p.count}`;
    if (p.start_order || p.end_order) return `chapters ${p.start_order || 1}–${p.end_order || 'last'}`;
    return p.all_chapters ? 'all chapters' : 'failed chapters';
  }
  if (action === 'single') return `chapter id ${p.chapter_id}`;
  // download / update_full
  return p.max_chapters ? `max ${p.max_chapters}` : '';
};

/**
 * Download Queue page: every chapter download runs here, one at a time.
 * Lists running → queued (in run order) → recently finished items, with
 * per-item actions and a queue-wide Pause/Resume. Polls every POLL_MS while open.
 * @param {{onViewBook: (id: number) => void}} props - opens BookDetails
 */
const QueuePage = ({ onViewBook }) => {
  const [data, setData] = useState({
    paused: false, pause_reason: '', wait_kind: '', next_check_at: '',
    estimates: {}, frequent_bans: false, block_events: [], items: [],
  });
  const [showHistory, setShowHistory] = useState(false);
  const [error, setError] = useState('');

  // useCallback keeps the same function between renders, so the effect
  // below (which lists it as a dependency) does not restart every render.
  const load = useCallback(() => {
    queueApi.list()
      .then(res => { setData(res.data); setError(''); })
      .catch(err => setError(errMsg(err)));
  }, []);

  // Load now, then poll. The cleanup clears the interval when the page closes.
  useEffect(() => {
    load();
    const t = setInterval(load, POLL_MS);
    return () => clearInterval(t);
  }, [load]);

  /**
   * Run one queue API call, then reload; show the error if it fails.
   * @param {() => Promise} call
   * @param {string} [confirmText] - ask first when given
   */
  const act = async (call, confirmText) => {
    if (confirmText && !confirm(confirmText)) return;
    try {
      await call();
      load();
    } catch (err) {
      alert(errMsg(err));
    }
  };

  // Destructuring with renaming: `pause_reason: reason` reads data.pause_reason into `reason`.
  const { paused, pause_reason: reason, wait_kind: waitKind, next_check_at: nextCheck,
    estimates, frequent_bans: frequentBans, block_events: blockEvents, items } = data;
  const openCount = items.filter(i => i.status === 'queued' || i.status === 'running').length;
  const queuedCount = items.filter(i => i.status === 'queued').length;  // last position (↓ disabled there)
  // An automatic wait (Cloudflare ban / daily limit) resumes by itself; a manual pause does not.
  const autoWait = paused && waitKind;
  const estimate = waitKind ? estimates?.[waitKind] : null;
  // "2026-12-05 07:05:00" → "07:05" (the date is obvious for a wait of a few hours).
  const hhmm = (ts) => (ts ? ts.slice(11, 16) : '');

  return (
    <Layout title="Download Queue" subtitle="Chapter downloads run here one book at a time, in this order">
      {/* Queue-wide controls */}
      <div className="bg-white rounded-lg shadow p-4 mb-4 flex flex-wrap items-center gap-3">
        <span className={`text-sm font-semibold ${paused ? 'text-amber-700' : 'text-green-700'}`}>
          {paused ? '⏸ Paused' : '▶ Running'}
        </span>
        <span className="text-sm text-gray-500">{openCount} open item(s)</span>
        <div className="flex-1" />
        {paused ? (
          <button onClick={() => act(queueApi.resume)}
            className="bg-green-600 hover:bg-green-700 text-white px-4 py-1.5 rounded text-sm font-medium transition">
            Resume queue
          </button>
        ) : (
          <button onClick={() => act(queueApi.pause)}
            className="bg-amber-500 hover:bg-amber-600 text-white px-4 py-1.5 rounded text-sm font-medium transition"
            title="Start no new items; the running one continues">
            Pause queue
          </button>
        )}
        <button onClick={() => act(queueApi.clearFinished)}
          className="border border-gray-300 hover:bg-gray-50 px-4 py-1.5 rounded text-sm transition">
          Clear finished
        </button>
      </div>

      {/* Automatic wait (Cloudflare ban / daily limit): resumes by itself. */}
      {autoWait && (
        <div className="mb-4 p-3 rounded border border-red-200 bg-red-50 text-sm text-red-800 space-y-1">
          <div>
            <strong>{waitKind === 'cf_ban' ? 'IP banned — waiting:' : 'Daily limit — waiting:'}</strong> {reason}.
            The interrupted item is back at the top.
          </div>
          <div>
            {waitKind === 'cf_ban'
              ? `Next check of the site at ${hhmm(nextCheck)}; the queue resumes by itself when the ban is over.`
              : `Retry at ${hhmm(nextCheck)} (accounts are rotated again).`}
            {' '}<em>Resume queue</em> retries right now.
          </div>
          {estimate && (
            <div>Usual reset time ≈ <strong>{estimate.time}</strong> (learned from {estimate.samples} episode(s)).</div>
          )}
        </div>
      )}
      {/* Advice when bans happen often (≥ 2 in 7 days). */}
      {frequentBans && (
        <div className="mb-4 p-3 rounded border border-amber-200 bg-amber-50 text-sm text-amber-800">
          Bans are getting frequent (2+ in the last 7 days): raise the chapter delay in Settings,
          or add reading breaks (PLAN.md, Phase 4 "Later").
        </div>
      )}
      {error && <div className="mb-4 p-3 rounded bg-red-50 text-red-700 text-sm">Could not load the queue: {error}</div>}

      <div className="bg-white rounded-lg shadow overflow-hidden">
        <table className="w-full">
          <thead>
            <tr className="bg-gray-50 text-left text-xs font-semibold text-gray-500 uppercase tracking-wider">
              <th className="p-3 w-12">#</th>
              <th className="p-3">Book</th>
              <th className="p-3">Action</th>
              <th className="p-3">Status</th>
              <th className="p-3">Details</th>
              <th className="p-3 text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-200">
            {items.length === 0 && (
              <tr><td colSpan={6} className="p-8 text-center text-gray-400 text-sm">
                The queue is empty. Download buttons on a book add it here.
              </td></tr>
            )}
            {items.map(item => {
              const p = item.progress;  // live counters, running item only
              return (
                <tr key={item.id} className={item.status === 'running' ? 'bg-indigo-50/50' : 'hover:bg-gray-50'}>
                  <td className="p-3 text-sm text-gray-500">{item.queue_position ?? ''}</td>
                  <td className="p-3">
                    <button onClick={() => onViewBook(item.book_id)}
                      className="font-medium text-gray-900 hover:text-blue-600 text-left transition">
                      {item.book_title || `Book ${item.book_id} (deleted?)`}
                    </button>
                  </td>
                  <td className="p-3 text-sm">
                    {QUEUE_ACTION_LABELS[item.action] || item.action}
                    <span className="text-gray-500"> {describeParams(item)}</span>
                  </td>
                  <td className="p-3">
                    <span className={`inline-block px-2 py-0.5 rounded-full text-xs font-semibold ${queueStatusColors[item.status] || ''}`}>
                      {item.status}
                    </span>
                  </td>
                  <td className="p-3 text-xs text-gray-600">
                    {p ? (
                      <>
                        <div>Chapter {p.current_index}/{p.total}: {p.current_title}</div>
                        <div className="text-gray-500">
                          {p.success_count} ok / {p.fail_count} failed
                          {p.identity && ` — access: ${p.identity}`}
                          {p.wait_seconds > 0 && ` — limit wait ${Math.ceil(p.wait_seconds / 60)} min`}
                        </div>
                      </>
                    ) : item.status === 'running' ? (
                      'Checking the site / extracting chapters…'
                    ) : (
                      item.message || ''
                    )}
                    <div className="text-gray-400">
                      {item.finished_at ? `finished ${item.finished_at}` : item.started_at ? `started ${item.started_at}` : `added ${item.created_at}`}
                    </div>
                  </td>
                  <td className="p-3 text-right whitespace-nowrap space-x-1">
                    {item.status === 'queued' && (
                      <>
                        <button onClick={() => act(() => queueApi.move(item.id, 'top'))} disabled={item.queue_position === 1}
                          className={`${ROW_BTN} border-gray-300 hover:bg-gray-100`} title="Run next">Top</button>
                        <button onClick={() => act(() => queueApi.move(item.id, 'up'))} disabled={item.queue_position === 1}
                          className={`${ROW_BTN} border-gray-300 hover:bg-gray-100`} title="Move up">↑</button>
                        <button onClick={() => act(() => queueApi.move(item.id, 'down'))} disabled={item.queue_position === queuedCount}
                          className={`${ROW_BTN} border-gray-300 hover:bg-gray-100`} title="Move down">↓</button>
                      </>
                    )}
                    {(item.status === 'queued' || item.status === 'running') && (
                      <button onClick={() => act(() => queueApi.cancel(item.id),
                        item.status === 'running' ? 'Stop this download after the current chapter?' : null)}
                        className={`${ROW_BTN} border-red-300 text-red-700 hover:bg-red-50`}>Cancel</button>
                    )}
                    {['done', 'failed', 'cancelled'].includes(item.status) && (
                      <>
                        <button onClick={() => act(() => queueApi.retry(item.id))}
                          className={`${ROW_BTN} border-blue-300 text-blue-700 hover:bg-blue-50`} title="Add the same job again at the end">Retry</button>
                        <button onClick={() => act(() => queueApi.remove(item.id))}
                          className={`${ROW_BTN} border-gray-300 hover:bg-gray-100`}>Remove</button>
                      </>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {/* Block history (site_block_events): when bans / daily limits started and ended. */}
      <div className="bg-white rounded-lg shadow mt-4">
        <button onClick={() => setShowHistory(s => !s)}
          className="w-full text-left p-4 text-sm font-semibold text-gray-700 flex justify-between">
          <span>
            Block history ({blockEvents.length})
            {estimates?.cf_ban && <span className="font-normal text-gray-500"> — usual ban reset ≈ {estimates.cf_ban.time} ({estimates.cf_ban.samples} sample(s))</span>}
            {estimates?.quota && <span className="font-normal text-gray-500"> — usual daily-limit reset ≈ {estimates.quota.time} ({estimates.quota.samples})</span>}
          </span>
          <span>{showHistory ? '▲' : '▼'}</span>
        </button>
        {showHistory && (
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-gray-50 text-left text-xs font-semibold text-gray-500 uppercase tracking-wider">
                <th className="p-3">Kind</th>
                <th className="p-3">Started</th>
                <th className="p-3" title="The reset happened between these two times">Reset between</th>
                <th className="p-3">Error / IP</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200">
              {blockEvents.length === 0 && (
                <tr><td colSpan={4} className="p-4 text-center text-gray-400">No bans or daily limits recorded yet.</td></tr>
              )}
              {blockEvents.map(e => (
                <tr key={e.id}>
                  <td className="p-3">{e.kind === 'cf_ban' ? 'IP ban' : 'Daily limit'}</td>
                  <td className="p-3 text-gray-600">{e.started_at}</td>
                  <td className="p-3 text-gray-600">
                    {e.ended_at ? `${e.last_seen_at} → ${e.ended_at}` : <span className="text-red-600">still on (last seen {e.last_seen_at})</span>}
                  </td>
                  <td className="p-3 text-gray-500">{[e.code, e.ip].filter(Boolean).join(' / ') || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </Layout>
  );
};

export default QueuePage;
