"""Self-checks for the pure text logic (no browser, no network, no DB writes).

Run from backend/ with the project venv:
    .venv\\Scripts\\python.exe tests\\test_render.py

Plain `assert` statements, no test framework: if a check fails, Python stops
with an AssertionError that shows the failing line. "All checks passed" means OK.

Note: importing app.services.* opens the real database (read-only use here —
the schema/migration step at import is idempotent and changes no data).
"""
import sys
import tempfile
from pathlib import Path

# Make `import app...` work when this file is run directly: put backend/ (the
# parent of tests/) at the front of Python's module search path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.docx_exporter import (apply_paragraphs, apply_rules,  # noqa: E402
                                        collapse_blank_lines, diff_rules)
from app.services.downloader import (AccessLimitError, detect_site_block,  # noqa: E402
                                     parse_chapter_html)
from app.services.translator import Translator, TranslateTask, parse_raw_file  # noqa: E402


def rule(find, replace, regex=False, case_sensitive=False, highlight=True):
    """Build one render rule dict in the shape build_render_rules() produces."""
    return {"find_text": find, "replace_text": replace, "regex": regex,
            "case_sensitive": case_sensitive, "highlight": highlight}


def visible_text(segments):
    """Join diff segments the way the preview shows the RESULT (struck-out text hidden)."""
    return "".join(seg["text"] for seg in segments if seg["type"] != "removed")


def check_corrections():
    """Per-book corrections: case-insensitive, applied in order."""
    rules = [rule("lộ khi", "Lộ Thời"), rule("Thời", "Thì")]
    # "Lộ khi" at a sentence start is capitalised but must still match.
    assert apply_rules("Lộ khi đi.", rules) == "Lộ Thì đi."
    # A case-sensitive rule (global plain cleaning rule) must NOT match other casing.
    assert apply_rules("ABC abc", [rule("abc", "x", case_sensitive=True)]) == "ABC x"


def check_diff_matches_apply():
    """The preview (diff_rules) must show exactly what apply_rules produces."""
    rules = [rule("a", "b"), rule("x", "Y"), rule(r"\d+", "#", regex=True, highlight=False)]
    for text in ["aax 12", "no match", "", "AAA a1x"]:
        assert visible_text(diff_rules(text, rules)) == apply_rules(text, rules), text

    # Known limitation (preview only — the exported DOCX uses apply_rules and is
    # always right): a later rule can't match text that spans an earlier
    # replacement, because the preview keeps each replacement as its own segment.
    # "aab" -> rule 1 -> "bbb"; rule 2 "bb" would match across two replaced "b"s.
    # TODO: re-scan the joined text if this ever matters for real corrections.
    chained = [rule("a", "b"), rule("bb", "C")]
    assert apply_rules("aab", chained) == "Cb"
    assert visible_text(diff_rules("aab", chained)) == "bbb"  # preview shows the intermediate text


def check_blank_lines():
    """collapse_blank_lines keeps at most one empty line and is idempotent."""
    raw = "\n\nA\n\n\n\nB\nC\n\n\n"
    once = collapse_blank_lines(raw)
    assert once == "A\n\nB\nC"
    assert collapse_blank_lines(once) == once  # idempotent: running twice changes nothing


def check_translated_paragraphs():
    """Translated text is cleaned per line, so a rule can't delete line breaks."""
    rules = [rule(r"\s+", " ", regex=True, highlight=False)]
    assert apply_paragraphs("a  b\nc", rules, preserve_newlines=True) == "a b\nc"


class _NoCleaning:
    """Stand-in for TextCleaner that leaves text unchanged (avoids reading DB rules)."""

    def clean(self, text):
        return text


def check_chapter_parser():
    """parse_chapter_html: second book-title is the chapter title, empty <p> dropped."""
    html = """<p class="book-title">Book</p><p class="book-title">Chương 1</p>
              <div class="content-body-wrapper"><p>One</p><p>  </p><p>Two</p></div>"""
    assert parse_chapter_html(html, _NoCleaning()) == ("Chương 1", "One\n\nTwo")
    # Escaped HTML inside a <p> (author-note links) → tags dropped, <br> = paragraph break.
    escaped = ("Note! &lt;br&gt; ở &lt;a target=_blank href=' style='color: blue'&gt;『"
               "&lt;span style='text-decoration: underline'&gt; chương 54 &lt;/span&gt;』&lt;/a&gt; a &lt; b")
    page = f'<div class="content-body-wrapper"><p>{escaped}</p></div>'
    assert parse_chapter_html(page, _NoCleaning())[1] == "Note!\n\nở 『 chương 54 』 a < b"
    try:
        parse_chapter_html("<p>no content</p>", _NoCleaning())
        raise AssertionError("expected ValueError for a page without content")
    except ValueError:
        pass
    # Content div with no text paragraphs → "Empty content" error, not an empty save.
    try:
        parse_chapter_html('<div class="content-body-wrapper"><p> </p></div>', _NoCleaning())
        raise AssertionError("expected ValueError for empty content")
    except ValueError as e:
        assert "Empty content" in str(e)
    # Access-limit notice (inside or instead of the content div) → AccessLimitError.
    limit_div = '<div style="margin-top: 2rem; text-align: center">Đã hết lượt truy cập.</div>'
    for page in (limit_div, f'<div class="content-body-wrapper">{limit_div}</div>'):
        try:
            parse_chapter_html(page, _NoCleaning())
            raise AssertionError("expected AccessLimitError")
        except AccessLimitError:
            pass


def check_raw_parser():
    """parse_raw_file: author/summary detection, chapter split, repeated heading removed."""
    raw = ("我的书\n作者：某人\n简介文字\n"
           "第1章 开始\n第1章 开始\n内容一\n"
           "第2章 继续\n内容二\n")
    with tempfile.TemporaryDirectory() as d:  # deleted automatically afterwards
        path = Path(d) / "book.txt"
        path.write_text(raw, encoding="utf-8")
        parsed = parse_raw_file(str(path))
    assert parsed["raw_title"] == "我的书"
    assert parsed["author"] == "某人"
    assert parsed["summary"] == "简介文字"
    assert [c["title"] for c in parsed["chapters"]] == ["第1章 开始", "第2章 继续"]
    assert parsed["chapters"][0]["content"] == "内容一"  # repeated title line dropped


def check_final_status():
    """Book status decision table after a translation run."""
    status = Translator._final_status
    task = TranslateTask(0)
    done = [{"download_status": "completed"}]
    assert status(task, False, False, 3, 0, done) == "completed"
    assert status(task, False, True, 3, 0, done) == "paused"          # hit max_chapters
    assert status(task, False, False, 0, 2, done) == "failed"
    assert status(task, False, False, 1, 1, done) == "completed_with_errors"
    assert status(task, True, False, 1, 0, [{"download_status": "pending"}]) == "paused"
    task.cancelled = True
    assert status(task, False, False, 3, 0, done) == "cancelled"


def check_api_disabled_after_fail_streak():
    """After API_MAX_FAILS API failures in a row, translate() goes web-only."""
    from app.services.translator import API_MAX_FAILS
    # object.__new__ skips __init__ (no DB reads); stubs replace network + DB logging.
    t = object.__new__(Translator)
    t._api_fail_streak = 0
    calls = []

    def api_fail(chunk):
        calls.append("api")
        raise RuntimeError("timeout")

    def web_ok(chunk):
        calls.append("web")
        return "vi"

    t._api_call, t._web_call = api_fail, web_ok
    t._log_translate_request = lambda *a, **k: None
    for _ in range(API_MAX_FAILS + 2):
        assert t.translate("中", method="api") == "vi"
    # API tried only API_MAX_FAILS times, web answered every call.
    assert calls.count("api") == API_MAX_FAILS, calls
    assert calls.count("web") == API_MAX_FAILS + 2, calls


def check_domain_normalizer():
    """Every way of typing the site domain gives the same URL + cookie domain."""
    from app.config import normalize_domain
    for typed in ["wikicv.org", ".wikicv.org", "https://wikicv.org", "https://wikicv.org/", " WikiCV.org "]:
        assert normalize_domain(typed) == ("https://wikicv.org", ".wikicv.org"), typed


def check_source_file_guard():
    """Raw-TXT filenames from the client can't escape the source folder."""
    from fastapi import HTTPException
    from app.api.translate import _source_dir, _source_file
    folder = _source_dir().resolve()
    assert _source_file("book.txt") == folder / "book.txt"
    # basename() strips the folders, so a traversal attempt stays inside the folder.
    assert _source_file("..\\..\\app\\config.py") == folder / "config.py"
    assert _source_file("../../app/config.py") == folder / "config.py"
    for bad in ["", "..", "."]:
        try:
            _source_file(bad)
            raise AssertionError(f"expected HTTP 400 for {bad!r}")  # !r = repr(), shows the quotes
        except HTTPException as e:
            assert e.status_code == 400


def check_drop_repeated_title():
    """A body that starts with (roughly) the chapter title loses that paragraph."""
    from app.services.docx_exporter import drop_repeated_title
    title = "Chương 3 vô sỉ tiểu sw sửa sang lại đăng?"
    # Same chapter number, slightly different text -> dropped.
    assert drop_repeated_title(title, "Chương 3 vô sỉ tiểu s*w* chỉnh * lý đăng?\n\nA\n\nB") == "A\n\nB"
    # Different number, no heading, or a long real paragraph -> kept.
    assert drop_repeated_title(title, "Chương 4 x\n\nA") == "Chương 4 x\n\nA"
    assert drop_repeated_title(title, "A\n\nB") == "A\n\nB"
    long_para = "Chương 3 " + "x" * 200
    assert drop_repeated_title(title, long_para) == long_para
    # Heading repeated twice, longer than 2x a short title (book 62 case) -> both dropped.
    assert drop_repeated_title("Chương 1", "Chương 1 chương 1\n\nChương 1 chương 1\n\nA") == "A"
    # Exact title without a number -> dropped; same heading mid-text -> kept.
    assert drop_repeated_title("Phần 2", "Phần 2\n\nA\n\nPhần 2") == "A\n\nPhần 2"
    # "Phần N" page holding a real "Chương 7" sub-heading -> kept.
    assert drop_repeated_title("Phần 5", "Chương 7 x\n\nA") == "Chương 7 x\n\nA"
    # Download path strips it too.
    page = ('<p class="book-title">B</p><p class="book-title">Chương 4</p><div class="content-body-wrapper">'
            '<p>Chương 4 chương 4</p><p>Text</p></div>')
    assert parse_chapter_html(page, _NoCleaning()) == ("Chương 4", "Text")


def check_fast_docx_matches_python_docx():
    """build_book_docx's O(1) paragraph insert gives the same XML as python-docx's
    own add_paragraph, with the rules applied (corrected text, not the raw one)."""
    import zipfile
    from app.services import docx_exporter as dx
    book = {"id": 0, "title": "T", "author": None, "seo_title_basic": "t", "is_translated": 0}
    chapters = [{"id": i, "chapter_order": i, "chapter_title": f"Chương {i}: Foo",
                 "chapter_content": "Foo bar\n\nfoo baz"} for i in (1, 2)]
    rules = [rule("foo", "Qux")]
    fast = dx._append_paragraph
    with tempfile.TemporaryDirectory() as tmp:
        # The file extension does not matter to python-docx.
        ref, new = Path(tmp) / "ref.out", Path(tmp) / "new.out"
        try:
            # Reference: python-docx's own (slow) add_paragraph.
            dx._append_paragraph = lambda doc, sect_pr, text, style=None: doc.add_paragraph(text, style)
            dx.build_book_docx(book, chapters, rules, ref)
        finally:
            dx._append_paragraph = fast
        dx.build_book_docx(book, chapters, rules, new)
        ref_xml, new_xml = (zipfile.ZipFile(p).read("word/document.xml") for p in (ref, new))
    assert ref_xml == new_xml
    text = new_xml.decode("utf-8")
    assert "Qux bar" in text and "Qux baz" in text and "Foo" not in text


def check_split_book_name():
    """Book heading -> (name before the first "/", other name or None)."""
    from app.services.extractor import split_book_name
    assert split_book_name("Tên A") == ("Tên A", None)
    assert split_book_name("Xuyên nhanh: A! / Xuyên nhanh: B") == ("Xuyên nhanh: A!", "Xuyên nhanh: B")
    assert split_book_name("A / B / C") == ("A", "B / C")
    assert split_book_name("A /") == ("A", None)


def check_same_title_books():
    """Two books with the same title get distinct slugs and are found by URL.

    Uses a throwaway DB file in a temp folder, never the live DB.
    """
    from app.database import NovelDatabase
    with tempfile.TemporaryDirectory() as tmp:
        db = NovelDatabase(str(Path(tmp) / "t.db"))
        a = db.add_book(title="Tên A", book_url="https://x/truyen/a")
        b = db.add_book(title="Tên A", book_url="https://x/truyen/b")
        c = db.add_book(title="Ten A!", book_url="https://x/truyen/c")  # same slug, other accents
        slugs = [db.get_book(i)["seo_title_basic"] for i in (a, b, c)]
        assert len(set(slugs)) == 3, slugs
        assert db.get_book_by_url("https://x/truyen/b/")["id"] == b  # trailing "/" ignored
        assert db.get_book_by_url("https://x/truyen/z") is None
        db._get_connection().close()  # release the file so Windows can delete the temp dir


def check_site_block_detector():
    """detect_site_block: Cloudflare ban page (EN + VN) found; chapter pages never match."""
    # Texts copied from DEV/CF-access-denied*.jpg; code and label in separate
    # tags on purpose (the real markup may split them like this).
    en = """<html><body><h1><span>Error</span> <span>1106</span></h1>
            <span>Ray ID: a61f1e08fd9a0442 •</span><h2>Access denied</h2>
            <p>The owner of this website (wikicv.org) has banned your IP address
            (2405:4802:93ae:2820:e08f:7709:a648:1728).</p>
            <p>Cloudflare Ray ID: <strong>a61f1e08fd9a0442</strong></p></body></html>"""
    assert detect_site_block(en) == {'code': '1106', 'ray_id': 'a61f1e08fd9a0442',
                                     'ip': '2405:4802:93ae:2820:e08f:7709:a648:1728'}
    vn = """<h1>Lỗi 1006</h1><span>Mã định danh Ray: a60769a159c4dd9a • 2026-11-26 08:09:43 UTC</span>
            <h2>Quyền truy cập bị từ chối</h2>
            <p>Chủ sở hữu trang web này (wikicv.org) đã chặn địa chỉ IP của bạn (113.163.232.11).</p>"""
    assert detect_site_block(vn) == {'code': '1006', 'ray_id': 'a60769a159c4dd9a', 'ip': '113.163.232.11'}
    # A chapter whose text quotes the ban page is still a chapter.
    chapter = f'<div class="content-body-wrapper"><p>{vn}</p></div>'
    assert detect_site_block(chapter) is None
    # Other pages: plain chapter-less page, access-limit notice.
    assert detect_site_block("<p>Ray of light, Error 1006</p>") is None
    assert detect_site_block('<div>Đã hết lượt truy cập.</div>') is None


def check_queue_outcome():
    """download_queue._outcome: how a finished job maps to the queue item's status."""
    from types import SimpleNamespace  # a plain object with the attributes we give it
    from app.services import download_queue as dq

    def dl(success=0, fail=0, cancel=False, blocked=None, limit=False):
        """Fake finished downloader with only the attributes _outcome reads."""
        return SimpleNamespace(_success_count=success, _fail_count=fail, _cancel_flag=cancel,
                               _blocked=blocked, _limit_reached=limit)

    assert dq._outcome(dl(5, 0)) == ('done', '5 downloaded, 0 failed')
    assert dq._outcome(dl(3, 2))[0] == 'done'            # partial success is still done
    assert dq._outcome(dl(0, 4))[0] == 'failed'          # nothing downloaded at all
    assert dq._outcome(None) == ('done', 'Nothing new to download')  # update-full, no news
    assert dq._outcome(dl(cancel=True))[0] == 'cancelled'
    # Ban / every identity limited → back to the head of the queue + wait for that kind.
    assert dq._outcome(dl(blocked={'code': '1006'})) == ('cf_ban', 'IP banned by Cloudflare (error 1006)')
    assert dq._outcome(dl(2, 0, limit=True))[0] == 'quota'
    # Server shutdown cancels the job, but it must survive for after the restart.
    dq._stopping = True
    try:
        assert dq._outcome(dl(cancel=True))[0] == 'requeue'
    finally:
        dq._stopping = False


def check_reset_estimate_and_schedule():
    """download_queue.estimate_reset + next_check_time: learn the reset time, check around it."""
    from datetime import datetime as dt
    from app.services.download_queue import estimate_reset, next_check_time

    def ev(seen, ended):
        """Block episode: last seen blocked at `seen`, working again at `ended` (None = open)."""
        return {'last_seen_at': seen, 'ended_at': ended}

    assert estimate_reset([]) is None
    assert estimate_reset([ev('2026-12-01 06:55:00', None)]) is None            # still open
    # Windows 06:55–07:05, 06:50–07:00, 07:00–07:20 → middles 07:00, 06:55, 07:10 → median 07:00.
    events = [ev('2026-12-01 06:55:00', '2026-12-01 07:05:00'),
              ev('2026-12-02 06:50:00', '2026-12-02 07:00:00'),
              ev('2026-12-03 07:00:00', '2026-12-03 07:20:00'),
              # Closed only by a download 9 h later: too vague, ignored.
              ev('2026-12-04 07:00:00', '2026-12-04 16:00:00')]
    assert estimate_reset(events) == (7 * 60, 3)

    seven = 7 * 60
    # No estimate → the regular interval.
    assert next_check_time(dt(2026, 12, 5, 1, 0), None, 30, 5) == dt(2026, 12, 5, 1, 30)
    # Far before the window (06:30–08:00) → the regular interval.
    assert next_check_time(dt(2026, 12, 5, 1, 0), seven, 30, 5) == dt(2026, 12, 5, 1, 30)
    # Window starts sooner than the regular interval → jump to the window start.
    assert next_check_time(dt(2026, 12, 5, 6, 20), seven, 30, 5) == dt(2026, 12, 5, 6, 30)
    # Inside the window → fast checks.
    assert next_check_time(dt(2026, 12, 5, 6, 40), seven, 30, 5) == dt(2026, 12, 5, 6, 45)
    # Today's window is over → regular interval (tomorrow's window is far away).
    assert next_check_time(dt(2026, 12, 5, 9, 0), seven, 30, 5) == dt(2026, 12, 5, 9, 30)
    # Late evening, the window is tomorrow 06:30: a 600-min interval is cut to it.
    assert next_check_time(dt(2026, 12, 5, 23, 0), seven, 600, 15) == dt(2026, 12, 6, 6, 30)


if __name__ == "__main__":
    # Run every function whose name starts with "check_" (in definition order).
    checks = [f for name, f in list(globals().items()) if name.startswith("check_")]
    for f in checks:
        f()
        print(f"ok  {f.__name__}")
    print(f"All {len(checks)} checks passed")
