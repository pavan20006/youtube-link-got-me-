import re
import shutil
import sqlite3
import tempfile
from os import environ
from pathlib import Path
from secrets import token_urlsafe
from threading import BoundedSemaphore, Lock
from time import monotonic, time

from flask import abort, g, request, send_file

from auth import accounts
from downloader import app, history_rows, local_download_path

app.config["MAX_CONTENT_LENGTH"] = 8192
app.config["PUBLIC_SITE"] = True
app.jinja_env.globals["public_site"] = True
app.jinja_env.globals["site_name"] = "SaveDrop"
account_mount = environ.get("SAVEDROP_ACCOUNT_STORAGE") or environ.get("RAILWAY_VOLUME_MOUNT_PATH")
app.config["ACCOUNT_STORAGE"] = Path(account_mount) / "savedrop" if account_mount else None
app.register_blueprint(accounts)
# Railway runs one Gunicorn worker. Leave threads available for cancelling and serving files.
processing_slots = BoundedSemaphore(2)
storage_root = Path(tempfile.gettempdir()) / "public-downloader"
storage_lock = Lock()
active_visitors = {}
storage_lifetime = 24 * 60 * 60
visitor_pattern = re.compile(r"[A-Za-z0-9_-]{43}")
storage_pattern = re.compile(r"(?:[A-Za-z0-9_-]{43}|account-[1-9][0-9]*)")
cookie_name = "__Host-video-downloader"
next_cleanup = 0


def expire_idle_visitors():
    global next_cleanup
    now = monotonic()
    if now < next_cleanup:
        return
    next_cleanup = now + 60
    cutoff = time() - storage_lifetime
    for directory in storage_root.iterdir():
        if directory.name in active_visitors or not storage_pattern.fullmatch(directory.name):
            continue
        try:
            if directory.is_dir() and directory.stat().st_mtime < cutoff:
                shutil.rmtree(directory)
        except OSError as error:
            app.logger.warning("Could not remove expired download storage: %s", error)


@app.get("/healthz")
def health():
    return "OK"


@app.before_request
def load_visitor():
    if request.endpoint not in {"index", "download_history", "download_history_entries", "cancel_download", "save_file", "save_account_file"}:
        return None
    if request.method == "POST" and request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
        abort(403)

    account = g.get("account")
    visitor = f"account-{account['id']}" if account else request.cookies.get(cookie_name, "")
    with storage_lock:
        storage_root.mkdir(mode=0o700, exist_ok=True)
        expire_idle_visitors()
        if not account and (not visitor_pattern.fullmatch(visitor) or not (storage_root / visitor).is_dir()):
            visitor = token_urlsafe(32)
        directory = storage_root / visitor
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.touch()
        active_visitors[visitor] = active_visitors.get(visitor, 0) + 1
    g.visitor = visitor
    g.download_folder = directory / "files"
    history_folder = app.config["ACCOUNT_STORAGE"] / "history" / visitor if account else directory
    g.history_path = history_folder / "history.sqlite3"
    if request.endpoint == "index" and request.method == "POST":
        g.processing_slot = processing_slots.acquire(blocking=False)


@app.after_request
def keep_storage_open_for_response(response):
    visitor = g.get("visitor")
    if not visitor:
        return response
    if not g.get("account"):
        response.set_cookie(cookie_name, visitor, max_age=storage_lifetime, secure=True, httponly=True, samesite="Lax", path="/")
    response.cache_control.no_store = True
    response.vary.add("Cookie")
    response.headers["X-Content-Type-Options"] = "nosniff"
    slot = g.get("processing_slot", False)

    def release():
        if slot:
            processing_slots.release()
        with storage_lock:
            if active_visitors[visitor] == 1:
                del active_visitors[visitor]
            else:
                active_visitors[visitor] -= 1
            (storage_root / visitor).touch(exist_ok=True)

    # File and progress responses still need their directory after the request view returns.
    response.direct_passthrough = False
    response.call_on_close(release)
    return response


@app.get("/files/<int:item_id>")
def save_file(item_id):
    if g.get("account"):
        abort(404)
    return serve_history_file(item_id)


@app.get("/account/<int:account_id>/files/<int:item_id>")
def save_account_file(account_id, item_id):
    account = g.get("account")
    if not account or account["id"] != account_id:
        abort(404)
    return serve_history_file(item_id)


def serve_history_file(item_id):
    try:
        rows = history_rows(item_id)
        if not rows:
            abort(404)
        path = local_download_path(rows[0]["path"])
        if not path.is_file():
            abort(404)
        return send_file(path, as_attachment=True, conditional=True, max_age=0)
    except (OSError, sqlite3.Error, ValueError):
        abort(404)
