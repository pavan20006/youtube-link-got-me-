import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from functools import lru_cache
from hashlib import sha256
from secrets import compare_digest, token_urlsafe
from threading import BoundedSemaphore, Lock
from time import monotonic, time

from flask import Blueprint, abort, current_app, g, redirect, render_template_string, request, url_for
from werkzeug.security import check_password_hash, generate_password_hash

accounts = Blueprint("accounts", __name__)
session_cookie = "__Host-savedrop-session"
csrf_cookie = "__Host-savedrop-csrf"
session_lifetime = 7 * 24 * 60 * 60
token_pattern = re.compile(r"[A-Za-z0-9_-]{43}")
username_pattern = re.compile(r"[A-Za-z0-9_.-]{3,32}")
auth_slots = BoundedSemaphore(2)
attempts_lock = Lock()
login_attempts = OrderedDict()
dummy_hash = generate_password_hash(token_urlsafe(32))

PAGE = """
<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ heading }} | {{ site_name }}</title>
<style>
  {% include 'app-style.css' %}
  .account-page { max-width: 29rem; }
  .account-form { display: grid; gap: 1rem; }
  .account-form input:not([type="hidden"]) {
    width: 100%;
    min-height: 3rem;
    padding: 0.625rem 0.75rem;
    border: 1px solid #c6d4c8;
    border-radius: 0.625rem;
    color: var(--ink);
  }
  .account-form small { display: block; margin-top: 0.3rem; color: var(--muted); }
  .account-error { padding: 0.75rem; border-radius: 0.625rem; background: #fff2ed; color: #812f26; margin-top: 0; }
</style>
<header class="site-header">
  {% include 'wordmark.html' %}
  <a class="nav-link" href="{{ url_for('index') }}">Back to downloader</a>
</header>
<main class="page-shell account-page">
  <h1 class="page-heading">{{ heading }}</h1>
  <div class="panel">
    {% if error %}<p class="account-error" role="alert">{{ error }}</p>{% endif %}
    {% if available %}
    <form class="account-form" method="post" action="{{ url_for('accounts.sign_up' if signup else 'accounts.sign_in') }}">
      <input type="hidden" name="csrf" value="{{ g.auth_csrf }}">
      <div class="field">
        <label for="username">Username</label>
        <input id="username" name="username" autocomplete="username" autocapitalize="none"
               spellcheck="false" minlength="3" maxlength="32" required value="{{ username }}">
        {% if signup %}<small>Use 3–32 letters, numbers, dots, underscores, or hyphens.</small>{% endif %}
      </div>
      <div class="field">
        <label for="password">Password</label>
        <input id="password" type="password" name="password"
               autocomplete="{{ 'new-password' if signup else 'current-password' }}"
               {% if signup %}minlength="12"{% endif %} maxlength="128" required>
        {% if signup %}<small>Use at least 12 characters.</small>{% endif %}
      </div>
      {% if signup %}
      <div class="field">
        <label for="confirm-password">Confirm password</label>
        <input id="confirm-password" type="password" name="confirm_password" autocomplete="new-password"
               minlength="12" maxlength="128" required>
      </div>
      {% endif %}
      <button class="primary" type="submit">{{ heading }}</button>
    </form>
    <p class="form-note">
      {% if signup %}
        Already have an account? <a href="{{ url_for('accounts.sign_in') }}">Sign in</a>
      {% else %}
        New to SaveDrop? <a href="{{ url_for('accounts.sign_up') }}">Create an account</a>
      {% endif %}
    </p>
    {% endif %}
  </div>
</main>
</html>
"""


def cookie_options():
    return {"path": "/", "httponly": True, "secure": True, "samesite": "Lax"}


@lru_cache(maxsize=1)
def initialize_database(path):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(path)) as database:
        database.executescript("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                account_id INTEGER NOT NULL REFERENCES accounts(id),
                expires INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS session_expiry ON sessions(expires);
        """)


def connect():
    path = current_app.config["ACCOUNT_STORAGE"] / "accounts.sqlite3"
    initialize_database(path)
    database = sqlite3.connect(path)
    database.row_factory = sqlite3.Row
    return database


def token_hash(token):
    return sha256(token.encode("ascii")).hexdigest()


@accounts.before_app_request
def load_account():
    if not current_app.config["ACCOUNT_STORAGE"]:
        return
    session = request.cookies.get(session_cookie, "")
    if token_pattern.fullmatch(session):
        with closing(connect()) as database:
            g.account = database.execute("""
                SELECT accounts.id, accounts.username FROM sessions
                JOIN accounts ON accounts.id = sessions.account_id
                WHERE sessions.token_hash = ? AND sessions.expires > ?
            """, (token_hash(session), int(time()))).fetchone()
    if request.blueprint == accounts.name or g.get("account"):
        csrf = request.cookies.get(csrf_cookie, "")
        if not token_pattern.fullmatch(csrf):
            csrf = token_urlsafe(32)
            g.new_auth_csrf = True
        g.auth_csrf = csrf


@accounts.after_app_request
def protect_account_response(response):
    if request.blueprint == accounts.name:
        response.cache_control.no_store = True
        response.vary.add("Cookie")
    if g.get("new_auth_csrf"):
        response.set_cookie(csrf_cookie, g.auth_csrf, max_age=session_lifetime, **cookie_options())
    return response


def require_csrf():
    token = request.form.get("csrf", "")
    if not token_pattern.fullmatch(token) or not compare_digest(token, g.auth_csrf):
        abort(403)


def start_session(database, account_id):
    token = token_urlsafe(32)
    now = int(time())
    database.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
    database.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token_hash(token), account_id, now + session_lifetime))
    return token


def signed_in_response(token):
    response = redirect(url_for("index"), code=303)
    response.set_cookie(session_cookie, token, max_age=session_lifetime, **cookie_options())
    g.auth_csrf = token_urlsafe(32)
    g.new_auth_csrf = True
    return response


def allow_login_attempt(username):
    now = monotonic()
    with attempts_lock:
        while login_attempts and next(iter(login_attempts.values()))[0] <= now:
            login_attempts.popitem(last=False)
        deadline, count = login_attempts.get(username, (now + 300, 0))
        if count >= 8:
            return False
        login_attempts[username] = (deadline, count + 1)
        if len(login_attempts) > 2048:
            login_attempts.popitem(last=False)
    return True


def account_page(signup, error="", status=200, username=""):
    return render_template_string(
        PAGE,
        heading="Create an account" if signup else "Sign in",
        signup=signup,
        available=bool(current_app.config["ACCOUNT_STORAGE"]),
        error=error,
        username=username,
    ), status


@accounts.route("/sign-in", methods=["GET", "POST"])
def sign_in():
    if not current_app.config["ACCOUNT_STORAGE"]:
        return account_page(False, "Sign-in is unavailable until account storage is set up.", 503)
    if g.get("account"):
        return redirect(url_for("index"), code=303)
    if request.method == "GET":
        return account_page(False)
    require_csrf()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    invalid_login = "The username or password is incorrect."
    if not username_pattern.fullmatch(username) or not 1 <= len(password) <= 128:
        return account_page(False, invalid_login, 401)
    if not allow_login_attempt(username.lower()) or not auth_slots.acquire(blocking=False):
        return account_page(False, "Too many sign-in attempts. Wait a few minutes and try again.", 429, username)
    try:
        with closing(connect()) as database, database:
            account = database.execute("SELECT id, password_hash FROM accounts WHERE username = ?", (username,)).fetchone()
            valid = check_password_hash(account["password_hash"] if account else dummy_hash, password)
            if not account or not valid:
                return account_page(False, invalid_login, 401, username)
            token = start_session(database, account["id"])
        with attempts_lock:
            login_attempts.pop(username.lower(), None)
        return signed_in_response(token)
    finally:
        auth_slots.release()


@accounts.route("/sign-up", methods=["GET", "POST"])
def sign_up():
    if not current_app.config["ACCOUNT_STORAGE"]:
        return account_page(True, "Sign-up is unavailable until account storage is set up.", 503)
    if g.get("account"):
        return redirect(url_for("index"), code=303)
    if request.method == "GET":
        return account_page(True)
    require_csrf()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if not username_pattern.fullmatch(username) or not 12 <= len(password) <= 128:
        return account_page(True, "Enter a valid username and a password of 12–128 characters.", 400)
    if password != request.form.get("confirm_password"):
        return account_page(True, "The passwords do not match.", 400, username)
    if not auth_slots.acquire(blocking=False):
        return account_page(True, "Account creation is busy. Try again in a moment.", 503, username)
    try:
        password_hash = generate_password_hash(password)
        with closing(connect()) as database, database:
            row = database.execute(
                "INSERT INTO accounts (username, password_hash) VALUES (?, ?) ON CONFLICT DO NOTHING RETURNING id",
                (username, password_hash),
            ).fetchone()
            if row is None:
                return account_page(True, "That username is already in use.", 409, username)
            token = start_session(database, row["id"])
        return signed_in_response(token)
    finally:
        auth_slots.release()


@accounts.post("/sign-out")
def sign_out():
    if g.get("account"):
        require_csrf()
        session = request.cookies[session_cookie]
        with closing(connect()) as database, database:
            database.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(session),))
    response = redirect(url_for("index"), code=303)
    response.delete_cookie(session_cookie, **cookie_options())
    return response
