"""
Login to the book site (wikicv) with a username/password, using Selenium.

How the site's login works (read from its /static/js/wiki/base-*.min.js):
the "Đăng nhập" button opens `<book_domain>/auth/dth` in a popup. That is an
OAuth-style round trip:

    wikicv /auth/dth  →  forum /dth/auth?code=...  →  forum /login (form)
    → (after submit) wikicv /auth/dth/callback?code=..., which creates
      wikicv's OWN `express.sid` session cookie. The callback page stays put
      (in the real popup it closes and the main page reloads), so we just
      load the home page afterwards to confirm.

Being logged in on the forum alone does NOT log wikicv in — the callback
must be reached. Also, `/auth/dth` answers HTTP 500 when the request
has no `Referer` header (a real click sends one, `driver.get()` does not), so
we navigate there with Chrome's DevTools `Page.navigate` + `referrer`.

Two users of `login_with_password()`:
  - AutoLogin / auto_login (Settings page): headless Chrome, then the
    wikicv cookies are saved to the DB.
  - downloader: logs its OWN visible Chrome in with a saved account when the
    access limit is hit (no cookie copying between browsers).
"""
import json
from urllib.parse import urlparse

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from app.config import COOKIE_KEYS, TRUYENWIKI
from app.database import get_database
from app.services.browser import is_logged_in, make_driver

# CSS selector GROUPS: "a, b, c" matches an element that fits ANY of them, so
# one find/wait covers every guess (the forum is NodeBB: name="username"/"password").
USER_FIELD = ('input[name="username"], input[name="email"], input[name="login"], '
              'input[type="email"]')
PASS_FIELD = 'input[name="password"], input[type="password"]'
SUBMIT_BTN = 'button[type="submit"], input[type="submit"], #login'

STEP_TIMEOUT = 20  # seconds to wait for each page change of the login round trip


def _on_book_site(driver) -> bool:
    """Wait condition: is the browser on the book site?

    Args:
        driver: a live WebDriver.

    Returns:
        True for any book-site page, including /auth/dth/callback. Compares
        host names only (urlparse(...).hostname), so the path does not matter.
    """
    return urlparse(driver.current_url).hostname == urlparse(TRUYENWIKI['book_domain']).hostname


def _open_login_handoff(driver):
    """Navigate to `<book_domain>/auth/dth` WITH a Referer header.

    `Page.navigate` is a Chrome DevTools command; unlike driver.get() it lets
    us set the referrer, which /auth/dth requires (500 without it). It returns
    as soon as navigation starts, so callers wait for the page they expect.
    """
    book = TRUYENWIKI['book_domain']
    driver.execute_cdp_cmd('Page.navigate', {'url': book + '/auth/dth', 'referrer': book + '/'})


def login_with_password(driver, username: str, password: str) -> tuple:
    """Log `driver` in to the book site with a username/password.

    Args:
        driver: a live WebDriver (headless or visible, hardened or not).
        username: account username / email.
        password: account password.

    Returns:
        (ok, message): ok=True when the book site shows us logged in.

    Side effects: clears ALL cookies of the browser (every domain — so the
    previous account is logged out of both the forum and wikicv), then
    network traffic to the book site and the forum.
    """
    wait = WebDriverWait(driver, STEP_TIMEOUT)
    # driver.delete_all_cookies() only clears the CURRENT page's domain;
    # this DevTools command clears the forum's session too.
    driver.execute_cdp_cmd('Network.clearBrowserCookies', {})

    # 1. Start the round trip → lands on the forum's login form.
    #    Page.navigate returns before the page changes, so first wait until we
    #    are on the forum's /login page; otherwise the field search could match
    #    an input on the page that was open before (e.g. a wikicv chapter).
    _open_login_handoff(driver)
    try:
        wait.until(lambda d: '/login' in d.current_url)
        user_input = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, USER_FIELD)))
    except TimeoutException:
        return False, f"Login form did not appear (stuck on {driver.current_url})."

    # 2. Fill + submit. Enter in the password field submits the form when no
    #    button matches.
    user_input.clear()
    user_input.send_keys(username)
    pass_input = driver.find_element(By.CSS_SELECTOR, PASS_FIELD)
    pass_input.clear()
    pass_input.send_keys(password)
    buttons = driver.find_elements(By.CSS_SELECTOR, SUBMIT_BTN)
    if buttons:
        buttons[0].click()
    else:
        pass_input.send_keys(Keys.RETURN)

    # 3. Leave the login page. Still on it after the timeout = rejected.
    try:
        wait.until(lambda d: '/login' not in d.current_url)
    except TimeoutException:
        return False, "Still on the forum login page — wrong username/password?"

    # 4. The forum redirects to wikicv's /auth/dth/callback?code=..., which
    #    sets wikicv's session cookie. That page never redirects further: on
    #    the real site it lives in the login popup, which closes, and the main
    #    page then reloads (`if (popup.closed) location.reload()`). So reaching
    #    ANY wikicv URL means the session exists. (We are on the forum after
    #    step 3, so the earlier /auth/dth hop cannot match here.)
    if not _wait(driver, _on_book_site):
        return False, f"Forum did not send us back to wikicv (stuck on {driver.current_url})."
    print(f"Back on wikicv: {driver.current_url}")

    # is_logged_in() loads the wikicv home page = the site's location.reload().
    if not is_logged_in(driver):
        return False, f"Forum login OK, but wikicv still shows the 'Đăng nhập' link (last page: {driver.current_url})."
    return True, "Logged in."


def _wait(driver, condition, timeout: int = STEP_TIMEOUT) -> bool:
    """WebDriverWait that returns True/False instead of raising TimeoutException.

    Args:
        driver: a live WebDriver.
        condition: function(driver) -> truthy when done (polled every 0.5 s).
        timeout: seconds before giving up.

    Returns:
        True if the condition became truthy in time, else False.
    """
    try:
        WebDriverWait(driver, timeout).until(condition)
        return True
    except TimeoutException:
        return False


class AutoLogin:
    """Settings-page login: headless login, then save the book-site cookies.

    Attributes:
        db: the shared Database instance (settings read/write).
        account_id: extra `site_accounts` row to save to; None = primary account.
    """

    def __init__(self, account_id: int = None):
        """Store the DB handle and target account. No browser is started yet.

        Args:
            account_id: id of an extra `site_accounts` row to save the cookies
                to. None = the primary account (`cookie_<name>` settings).
        """
        self.db = get_database()
        self.account_id = account_id

    def _save_cookies(self, cookies: dict):
        """Save cookies: extra account → its JSON column; primary → `cookie_<name>` settings.

        Side effects: DB writes.
        """
        if self.account_id is not None:
            # json.dumps turns the dict into JSON text for the TEXT column.
            self.db.set_site_account_cookies(self.account_id, json.dumps(cookies))
            print(f"Saved {len(cookies)} cookies to extra account id={self.account_id}")
            return
        for name, value in cookies.items():
            self.db.update_setting(f"cookie_{name}", value)
            print(f"Saved cookie: {name}")

    def perform_login(self, username: str, password: str) -> dict:
        """Log in headless and save the book site's cookies.

        Returns:
            dict: {"success": bool, "message": str}. Errors are caught and
            returned as success=False rather than raised.

        Args:
            username: account username / email.
            password: account password.

        Side effects: starts (and always quits) a headless Chrome. Only after
        a successful login: for the primary account saves
        account_username/password, then saves the cookies. A failed login
        (e.g. a typo) writes nothing, so the working credentials are kept.
        """
        # harden=False: no ad blocking / eager loads — login pages may need them.
        driver = make_driver(headless=True, harden=False)
        try:
            ok, message = login_with_password(driver, username, password)
            print(f"Login: {message}")
            if not ok:
                return {"success": False, "message": f"Login failed: {message} Nothing saved."}

            # is_logged_in() left the browser on the book site's home page, so
            # get_cookies() returns the book site's cookies (incl. its express.sid).
            cookies = {c['name']: c['value'] for c in driver.get_cookies()
                       if c['name'] in COOKIE_KEYS}
            # Empty = the site renamed its session cookie: saving {} would wipe
            # the account's old cookies, so report it instead.
            if not cookies:
                return {"success": False,
                        "message": "Logged in, but none of the known cookies (COOKIE_KEYS) were set. Nothing saved."}

            # TODO: account_password is stored in plaintext in the settings
            # table; encrypt it or stop storing it (PLAN.md Phase 3).
            if self.account_id is None:
                self.db.update_setting("account_username", username)
                self.db.update_setting("account_password", password)
            self._save_cookies(cookies)
            return {"success": True,
                    "message": f"Login successful. Saved {len(cookies)} cookies: {', '.join(cookies)}."}
        except Exception as e:
            return {"success": False, "message": f"Auto-login error: {e}"}
        finally:
            # `finally` runs even after `return`, so Chrome is always closed.
            driver.quit()


def auto_login(username: str, password: str, account_id: int = None) -> dict:
    """Convenience wrapper used by the Settings API.

    Args:
        username: account username / email.
        password: account password.
        account_id: extra `site_accounts` row to save the cookies to;
            None = primary account (`cookie_<name>` settings).

    Returns:
        dict: {"success": bool, "message": str} from AutoLogin.perform_login.

    Side effects: see AutoLogin.perform_login (browser, network, DB writes).
    """
    return AutoLogin(account_id).perform_login(username, password)
