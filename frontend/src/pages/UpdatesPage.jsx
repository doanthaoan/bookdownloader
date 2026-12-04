import React, { useState } from 'react';
import { bookApi, errMsg } from '../api';
import { WEB_STATUS } from '../constants';
import Layout from '../components/Layout';

/**
 * Updates page: asks the backend which ongoing books have new chapters
 * and lets the user append them (continue-extract), or queue Update &
 * Download for one or all of them (download queue).
 * @param {{onViewBook: (id: number) => void}} props - opens BookDetails
 */
const UpdatesPage = ({ onViewBook }) => {
  const [updatedBooks, setUpdatedBooks] = useState([]);
  const [loading, setLoading] = useState(false);
  // `checked` distinguishes "never checked" from "checked, nothing new".
  const [checked, setChecked] = useState(false);
  const [message, setMessage] = useState('');

  /** Run the update check (API call: bookApi.checkUpdates; sets list + message). */
  const handleCheck = async () => {
    setLoading(true);
    setMessage('');
    try {
      const res = await bookApi.checkUpdates();
      setUpdatedBooks(res.data.books || []);
      setChecked(true);
      setMessage(`Checked ${res.data.updated} book(s) with new chapters.`);
    } catch (err) {
      setMessage('Error checking updates: ' + errMsg(err));
    } finally {
      setLoading(false);
    }
  };

  /**
   * Start appending new chapters for one book (API call: bookApi.continueExtract).
   * @param {number} bookId
   */
  const handleContinueExtract = async (bookId) => {
    try {
      await bookApi.continueExtract(bookId);
      alert('Continue extraction started. New chapters will be appended.');
    } catch (err) {
      alert('Error: ' + errMsg(err));
    }
  };

  /**
   * Queue "Update & Download" (extract new chapters, then download them) for
   * the given books, one request each (API call: bookApi.updateFull). They
   * run one at a time on the Queue page. A book already queued answers 409
   * and is reported, not fatal.
   * @param {number[]} ids
   */
  const queueUpdates = async (ids) => {
    const errors = [];
    // for...of with await = one request after another (keeps the queue order = list order).
    for (const id of ids) {
      try {
        await bookApi.updateFull(id);
      } catch (err) {
        const title = updatedBooks.find(b => b.id === id)?.title || id;
        errors.push(`${title}: ${errMsg(err)}`);
      }
    }
    const ok = ids.length - errors.length;
    alert(`${ok} book(s) added to the download queue.` + (errors.length ? `\n\nNot added:\n${errors.join('\n')}` : ''));
  };

  return (
    <Layout title="Updates" subtitle="Check ongoing books for new chapters">
      <div className="bg-white rounded-lg shadow p-6 mb-6">
        <p className="text-sm text-gray-600 mb-4">
          Scans all books with web status <strong>"{WEB_STATUS.ONGOING}"</strong> (Ongoing) or <strong>"{WEB_STATUS.UNVERIFIED}"</strong> (Unknown)
          to see if the latest chapter has changed since your last extraction.
        </p>
        <button
          onClick={handleCheck}
          disabled={loading}
          className="bg-blue-600 hover:bg-blue-700 disabled:bg-gray-400 text-white px-5 py-2 rounded text-sm font-medium transition"
        >
          {loading ? 'Checking...' : 'Check for Updates'}
        </button>
        {message && (
          <div className="mt-3 p-3 bg-blue-50 text-blue-700 rounded border border-blue-200 text-sm">{message}</div>
        )}
      </div>

      {checked && updatedBooks.length === 0 && (
        <div className="bg-white rounded-lg shadow p-6 text-center text-gray-400 text-sm">
          No updates found. All ongoing books are up to date.
        </div>
      )}

      {updatedBooks.length > 0 && (
        <div className="mb-3 flex justify-end">
          <button
            onClick={() => queueUpdates(updatedBooks.map(b => b.id))}
            className="bg-teal-600 hover:bg-teal-700 text-white px-4 py-2 rounded text-sm font-medium transition"
            title="Add Update & Download for every book below to the download queue"
          >
            Queue all ({updatedBooks.length}) for Update & Download
          </button>
        </div>
      )}

      {updatedBooks.length > 0 && (
        <div className="bg-white rounded-lg shadow overflow-hidden">
          <table className="w-full">
            <thead>
              <tr className="bg-gray-50 text-left text-xs font-semibold text-gray-500 uppercase tracking-wider">
                <th className="px-6 py-4">Title</th>
                <th className="px-6 py-4">Author</th>
                <th className="px-6 py-4">Old Latest</th>
                <th className="px-6 py-4">New Latest</th>
                <th className="px-6 py-4 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200">
              {updatedBooks.map(b => (
                <tr key={b.id} className="hover:bg-gray-50 transition">
                  <td className="px-6 py-4">
                    <button onClick={() => onViewBook(b.id)} className="font-medium text-gray-900 hover:text-blue-600 transition">
                      {b.title}
                    </button>
                  </td>
                  <td className="px-6 py-4 text-sm text-gray-500">{b.author || '—'}</td>
                  <td className="px-6 py-4 text-sm text-gray-500 truncate max-w-[200px]">{b.old_last_chapter || '—'}</td>
                  <td className="px-6 py-4 text-sm text-blue-600 truncate max-w-[200px]">{b.new_last_chapter}</td>
                  <td className="px-6 py-4 text-right whitespace-nowrap space-x-2">
                    <button
                      onClick={() => queueUpdates([b.id])}
                      className="text-xs bg-teal-600 hover:bg-teal-700 text-white px-3 py-1.5 rounded transition"
                      title="Extract the new chapters and download them (via the download queue)"
                    >
                      Queue Update & Download
                    </button>
                    <button
                      onClick={() => handleContinueExtract(b.id)}
                      className="text-xs bg-indigo-600 hover:bg-indigo-700 text-white px-3 py-1.5 rounded transition"
                    >
                      Continue Extract
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Layout>
  );
};

export default UpdatesPage;
