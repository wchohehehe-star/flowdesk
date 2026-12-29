"""flowdesk: local Taiwan and US sector money-flow dashboard."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from data_api import (
    api_token,
    bearer_from_header,
    build_data_snapshot,
    endpoint_enabled,
    parse_symbols,
    query_has_token,
    token_matches,
)
from tw_brokers import (
    get_broker_report,
    get_broker_scan,
    get_special_monitor,
    get_stock_chart,
    public_broker_monitor,
    public_broker_report,
    public_broker_scan,
)
from hold_screen import get_hold_board, lookup_ticker
from tw_screen import get_report
from tw_sectors import get_tw_sectors
from us_sectors import get_us_sectors

HOST = os.environ.get("FLOWDESK_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT") or os.environ.get("FLOWDESK_PORT", "8765"))
PASSWORD = os.environ.get("FLOWDESK_PASSWORD", "")
COOKIE_NAME = "flowdesk_auth"
SESSION_TTL = 7 * 24 * 3600
LOGIN_WINDOW = 15 * 60
LOGIN_LIMIT = 8
API_FAIL_LIMIT = 20
_AUTH_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}
_API_FAILS: dict[str, list[float]] = {}
_GLOBAL_LOGIN_FAILS: list[float] = []
THROTTLE_KEY_CAP = 1024
_REQUESTS = threading.BoundedSemaphore(32)
STATIC = (Path(__file__).resolve().parent / "static").resolve()
EXTRA_HOSTS = {h.strip().lower() for h in os.environ.get("FLOWDESK_ALLOWED_HOSTS", "").split(",") if h.strip()}

ROUTES = {
    "/api/flow": get_report,
    "/api/tw/sectors": get_tw_sectors,
    "/api/us/sectors": get_us_sectors,
}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def public_bind() -> bool:
    return HOST not in {"127.0.0.1", "localhost", "::1"} or bool(os.environ.get("RENDER"))


def password_configured() -> bool:
    return bool(PASSWORD)


def secrets_match(left: str, right: str) -> bool:
    return hmac.compare_digest(
        hashlib.sha256(left.encode("utf-8")).digest(),
        hashlib.sha256(right.encode("utf-8")).digest(),
    )


def issue_session() -> str:
    expires = str(int(time.time()) + SESSION_TTL)
    nonce = secrets.token_hex(16)
    signature = hmac.new(PASSWORD.encode(), f"{expires}.{nonce}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{nonce}.{signature}"


def session_valid(value: str) -> bool:
    parts = (value or "").split(".")
    if len(parts) != 3 or not PASSWORD:
        return False
    expires, nonce, signature = parts
    if not expires.isdigit() or int(expires) < int(time.time()):
        return False
    expected = hmac.new(PASSWORD.encode(), f"{expires}.{nonce}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def client_key(handler) -> str:
    """Local binds ignore forwarding headers. On Render, docs say the client is the first X-Forwarded-For hop."""
    peer = handler.client_address[0] if handler.client_address else "unknown"
    if not public_bind():
        return peer
    forwarded = handler.headers.get("X-Forwarded-For") or ""
    hops = [part.strip() for part in forwarded.split(",") if part.strip()]
    if hops:
        return hops[0]
    return peer


def _trim_bucket(bucket: dict[str, list[float]]) -> None:
    if len(bucket) <= THROTTLE_KEY_CAP:
        return
    oldest = sorted(bucket, key=lambda key: bucket[key][-1] if bucket[key] else 0)
    for key in oldest[: len(bucket) - THROTTLE_KEY_CAP]:
        bucket.pop(key, None)


def too_many(bucket: dict[str, list[float]], key: str, limit: int) -> bool:
    now = time.time()
    with _AUTH_LOCK:
        recent = [stamp for stamp in bucket.get(key, []) if now - stamp < LOGIN_WINDOW]
        if recent:
            bucket[key] = recent
        else:
            bucket.pop(key, None)
        _trim_bucket(bucket)
        return len(recent) >= limit


def note_failure(bucket: dict[str, list[float]], key: str) -> None:
    with _AUTH_LOCK:
        bucket.setdefault(key, []).append(time.time())
        _trim_bucket(bucket)


def login_delay(key: str) -> float:
    now = time.time()
    with _AUTH_LOCK:
        key_fails = [stamp for stamp in _LOGIN_FAILS.get(key, []) if now - stamp < LOGIN_WINDOW]
        global_fails = [stamp for stamp in _GLOBAL_LOGIN_FAILS if now - stamp < LOGIN_WINDOW]
        _GLOBAL_LOGIN_FAILS[:] = global_fails
    # A correct password is never rejected just because other people failed.
    steps = max(len(key_fails), min(len(global_fails), 6))
    return min(0.25 * (2 ** max(steps - 1, 0)), 2.0) if steps else 0.0


def note_login_failure(key: str) -> None:
    note_failure(_LOGIN_FAILS, key)
    with _AUTH_LOCK:
        _GLOBAL_LOGIN_FAILS.append(time.time())
        if len(_GLOBAL_LOGIN_FAILS) > 200:
            del _GLOBAL_LOGIN_FAILS[:-200]


def host_allowed(header: str | None) -> bool:
    """Blocks DNS-rebinding: only localhost, this machine's Tailscale name, or names listed in FLOWDESK_ALLOWED_HOSTS."""
    host = (header or "").strip().lower()
    if host.startswith("["):
        host = host.split("]")[0] + "]"
    else:
        host = host.split(":")[0]
    return (
        host in {"127.0.0.1", "localhost", "[::1]"}
        or host.endswith(".ts.net")
        or host.endswith(".onrender.com")
        or host in EXTRA_HOSTS
    )


def safe_next(value: str | None) -> str:
    text = (value or "/").strip()
    if text.startswith("/") and not text.startswith("//") and "\\" not in text and all(ord(c) >= 32 for c in text):
        return text
    return "/"


def login_page(error: bool, next_url: str) -> bytes:
    message = '<p class="up">密碼不正確，請再試一次。</p>' if error else ""
    page = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>flowdesk 登入</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <header class="top"><div>
    <p class="eyebrow">flowdesk 資金流向</p>
    <h1>登入</h1>
    <p class="lede">輸入密碼後就可以看台股與美股族群資金流向。</p>
  </div></header>
  <main>
    <section class="detail">
      {message}
      <form method="post" action="/login">
        <input type="hidden" name="next" value="{html.escape(next_url, quote=True)}">
        <label for="password">密碼</label>
        <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
        <p><button type="submit">登入</button></p>
      </form>
    </section>
  </main>
</body>
</html>"""
    return page.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "flowdesk"
    sys_version = ""

    def send_body(self, status: int, body: bytes, content_type: str, extra_headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status: int, payload: dict):
        self.send_body(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def send_redirect(self, location: str, extra_headers: dict | None = None):
        self.send_body(303, b"", "text/plain; charset=utf-8", {"Location": location, **(extra_headers or {})})

    def cookie_secure(self) -> bool:
        if public_bind():
            return True
        return os.environ.get("FLOWDESK_COOKIE_SECURE") == "1" or self.headers.get("X-Forwarded-Proto") == "https"

    def auth_cookie(self, value: str) -> str:
        parts = [f"{COOKIE_NAME}={value}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={SESSION_TTL}"]
        if self.cookie_secure():
            parts.append("Secure")
        return "; ".join(parts)

    def authorized(self) -> bool:
        if not PASSWORD:
            return not public_bind()
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME:
                return session_valid(value)
        return False

    def check_auth(self, path: str) -> bool:
        public_static = {"/login", "/style.css", "/healthz", "/manifest.webmanifest", "/icon.svg", "/app.js"}
        if public_bind() and not password_configured():
            if path in {"/healthz", "/login", "/style.css"}:
                return True
            self.send_body(503, "登入尚未設定".encode("utf-8"), "text/plain; charset=utf-8")
            return False
        if not PASSWORD or self.authorized() or path in public_static:
            return True
        if path.startswith("/api/"):
            self.send_json(401, {"error": "請先登入"})
        else:
            target = urllib.parse.quote(self.path, safe="/?=&%")
            self.send_redirect(f"/login?next={urllib.parse.quote(target, safe='')}")
        return False

    def do_GET(self):
        if not host_allowed(self.headers.get("Host")):
            self.send_body(403, "不允許的主機名稱".encode("utf-8"), "text/plain; charset=utf-8")
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/logout":
            self.send_body(405, "請用登出按鈕".encode("utf-8"), "text/plain; charset=utf-8")
            return
        if path == "/api/data":
            self.handle_data_api(parsed)
            return
        if not self.check_auth(path):
            return
        if path == "/healthz":
            self.send_json(200, {"ok": True})
            return
        if path == "/login":
            if (not PASSWORD and not public_bind()) or self.authorized():
                query = urllib.parse.parse_qs(parsed.query)
                self.send_redirect(safe_next((query.get("next") or ["/"])[0]))
                return
            query = urllib.parse.parse_qs(parsed.query)
            error = (query.get("error") or [""])[0] == "1"
            next_url = safe_next((query.get("next") or ["/"])[0])
            self.send_body(200, login_page(error, next_url), "text/html; charset=utf-8")
            return
        if path == "/api/hold":
            try:
                self.send_json(200, get_hold_board())
            except Exception:
                self.send_json(502, {"error": "中長期選股資料讀不到"})
            return
        if path == "/api/hold/lookup":
            query = urllib.parse.parse_qs(parsed.query)
            ticker = (query.get("ticker") or [""])[0]
            try:
                self.send_json(200, lookup_ticker(ticker))
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
            except Exception:
                self.send_json(502, {"error": "這檔股票暫時查不到"})
            return
        if path == "/api/tw/chart":
            query = urllib.parse.parse_qs(parsed.query)
            code = (query.get("code") or [""])[0]
            b = (query.get("b") or [""])[0]
            bhid = (query.get("bhid") or [""])[0]
            broker_name = (query.get("broker") or [""])[0]
            signal_date = (query.get("signal") or [""])[0]
            try:
                self.send_json(200, get_stock_chart(code, b, bhid, broker_name, signal_date))
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
            except Exception as exc:
                self.send_json(502, {"error": str(exc)})
            return
        if path == "/api/tw/brokers/monitor":
            try:
                self.send_json(200, public_broker_monitor(get_special_monitor()))
            except Exception as exc:
                self.send_json(502, {"error": str(exc)})
            return
        if path == "/api/tw/brokers/scan":
            try:
                self.send_json(200, public_broker_scan(get_broker_scan()))
            except Exception as exc:
                self.send_json(502, {"error": str(exc)})
            return
        if path == "/api/tw/brokers":
            query = urllib.parse.parse_qs(parsed.query)
            code = (query.get("code") or ["2330"])[0]
            try:
                self.send_json(200, public_broker_report(get_broker_report(code)))
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
            except Exception as exc:
                self.send_json(502, {"error": str(exc)})
            return
        builder = ROUTES.get(path)
        if builder:
            try:
                self.send_json(200, builder())
            except Exception as exc:
                self.send_json(502, {"error": str(exc)})
            return
        if path == "/":
            path = "/index.html"
        file_path = (STATIC / path.lstrip("/")).resolve()
        if not file_path.is_relative_to(STATIC) or not file_path.is_file():
            self.send_body(404, b"not found", "text/plain; charset=utf-8")
            return
        content_type = CONTENT_TYPES.get(file_path.suffix, "application/octet-stream")
        self.send_body(200, file_path.read_bytes(), content_type)

    do_HEAD = do_GET

    def handle_data_api(self, parsed):
        query = urllib.parse.parse_qs(parsed.query)
        if query_has_token(query):
            self.send_json(400, {"error": "token must be sent in the Authorization header"})
            return
        if not endpoint_enabled():
            self.send_json(503, {"error": "data endpoint disabled"})
            return
        provided = bearer_from_header(self.headers.get("Authorization"))
        if not token_matches(provided, api_token()):
            key = client_key(self)
            if too_many(_API_FAILS, key, API_FAIL_LIMIT):
                self.send_json(429, {"error": "too many requests"})
                return
            note_failure(_API_FAILS, key)
            self.send_json(401, {"error": "unauthorized"})
            return
        try:
            symbols = parse_symbols((query.get("symbols") or [""])[0])
            self.send_json(200, build_data_snapshot(symbols))
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception:
            self.send_json(502, {"error": "data unavailable"})

    def do_PUT(self):
        self._reject_data_write()

    def do_PATCH(self):
        self._reject_data_write()

    def do_DELETE(self):
        self._reject_data_write()

    def _reject_data_write(self):
        if not host_allowed(self.headers.get("Host")):
            self.send_body(403, "不允許的主機名稱".encode("utf-8"), "text/plain; charset=utf-8")
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/data":
            self.send_json(405, {"error": "GET only"})
            return
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if not host_allowed(self.headers.get("Host")):
            self.send_body(403, "不允許的主機名稱".encode("utf-8"), "text/plain; charset=utf-8")
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/data":
            self.send_json(405, {"error": "GET only"})
            return
        if path == "/logout":
            if not self._same_origin():
                self.send_body(403, "forbidden".encode("utf-8"), "text/plain; charset=utf-8")
                return
            expired = f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            if self.cookie_secure():
                expired += "; Secure"
            self.send_redirect("/login" if PASSWORD else "/", {"Set-Cookie": expired})
            return
        if path != "/login" or not PASSWORD:
            self.send_json(404, {"error": "not found"})
            return
        if not self._same_origin():
            self.send_body(403, "forbidden".encode("utf-8"), "text/plain; charset=utf-8")
            return
        key = client_key(self)
        delay = login_delay(key)
        if delay:
            time.sleep(delay)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 4096:
            self.send_body(400, "bad request".encode("utf-8"), "text/plain; charset=utf-8")
            return
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        next_url = safe_next((form.get("next") or ["/"])[0])
        submitted = (form.get("password") or [""])[0]
        if secrets_match(submitted, PASSWORD):
            self.send_redirect(next_url, {"Set-Cookie": self.auth_cookie(issue_session())})
        else:
            note_login_failure(key)
            self.send_redirect(f"/login?error=1&next={urllib.parse.quote(next_url, safe='')}")

    def _same_origin(self) -> bool:
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site in {"cross-site", "same-site"}:
            return False
        origin = (self.headers.get("Origin") or "").strip()
        host = (self.headers.get("Host") or "").strip().lower()
        if not origin:
            return site in {"", "same-origin", "none"}
        if origin.lower() == "null":
            # Old pages sent Referrer-Policy: no-referrer, so Chrome posts Origin: null.
            # Accept that only when the browser also says the request is same-origin.
            return site == "same-origin"
        parsed = urllib.parse.urlsplit(origin)
        return parsed.netloc.lower() == host

    def log_message(self, fmt, *args):
        message = fmt % args
        lowered = message.lower()
        if "authorization" in lowered or "bearer " in lowered or "token=" in lowered:
            message = "[redacted]"
        print("[%s] %s" % (self.log_date_time_string(), message))


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def load_published_snapshot() -> None:
    """Read the public data-branch snapshot. Failure leaves the old cold-start path."""
    import urllib.request

    from board_snapshot import parse_snapshot_bytes
    from tw_sectors import adopt_published_snapshot

    url = os.environ.get(
        "FLOWDESK_SNAPSHOT_URL",
        "https://raw.githubusercontent.com/wchohehehe-star/flowdesk/data/tw_board.json",
    )
    if os.environ.get("FLOWDESK_SNAPSHOT_DISABLE") == "1":
        return
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "flowdesk-snapshot"})
        with urllib.request.urlopen(request, timeout=3) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        payload, reason = parse_snapshot_bytes(raw)
        if not payload:
            print(f"[snapshot] ignored: {reason}")
            return
        adopt_published_snapshot(payload)
        print(f"[snapshot] loaded {payload.get('quote_date')} {payload.get('generated_at')}")
    except Exception as exc:
        print(f"[snapshot] fallback to live build: {exc}")


def main():
    url = f"http://{HOST}:{PORT}"
    load_published_snapshot()
    open_browser = os.environ.get("FLOWDESK_NO_BROWSER") != "1" and HOST in {"127.0.0.1", "localhost"}
    try:
        server = Server((HOST, PORT), Handler)
    except OSError:
        print(f"flowdesk 已經在 {url} 執行，直接開啟。")
        if open_browser:
            webbrowser.open(url)
        return
    mode = "已啟用密碼登入" if PASSWORD else "本機模式（不需密碼）"
    print(f"flowdesk 在 {url}（{mode}）")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
