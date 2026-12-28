#!/usr/bin/env python3
"""Local AI Cloud Compute Gateway: the dashboard (port 3000) and the address AI programs use (port 3001)."""
import base64
import hashlib
import hmac
import http.server
import json
import math
import mimetypes
import os
import re
import secrets
import signal
import threading
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from gateway import LIMITS, LOCAL, REASONS, RULES, ClientGone, Gateway, LocalDown, Refused
from providers import PRICES_FROM, SERVICES, Catalog, CloudError, fetch
from store import Store

PUBLIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
PORT = int(os.environ.get("PORT", "3000"))
API_PORT = int(os.environ.get("API_PORT", "3001"))
PASSWORD = os.environ.get("APP_PASSWORD", "")
LOGIN_DAYS = 30
LONGEST_REQUEST = 100_000_000  # bytes; long chats with pictures


class Login:
    """Signed cookies, and a limit on guessing"""

    def __init__(self, store):
        salt = store.get("cookie_key")
        if not salt:
            salt = secrets.token_hex(32)
            store.set("cookie_key", salt)
        self.key = hashlib.sha256((salt + PASSWORD).encode()).digest()  # a new password ends old logins
        self.lock = threading.Lock()
        self.wrong = []

    def sign(self, until):
        return base64.urlsafe_b64encode(hmac.new(self.key, str(until).encode(), hashlib.sha256).digest()).decode().rstrip("=")

    def cookie(self):
        until = int(time.time()) + LOGIN_DAYS * 86400
        return f"ai_gateway={until}.{self.sign(until)}; Path=/; HttpOnly; SameSite=Strict; Max-Age={LOGIN_DAYS * 86400}"

    def valid(self, header):
        try:
            until, _, signature = SimpleCookie(header or "")["ai_gateway"].value.partition(".")
            return hmac.compare_digest(signature.encode(), self.sign(int(until)).encode()) and int(until) > time.time()
        except (KeyError, ValueError, CookieError):
            return False

    def check(self, password):
        with self.lock:
            now = time.monotonic()
            self.wrong = [t for t in self.wrong if now - t < 300]
            if len(self.wrong) >= 10:
                raise Refused("Too many wrong passwords. Try again in a few minutes.")
            if PASSWORD and isinstance(password, str) and hmac.compare_digest(password.encode(), PASSWORD.encode()):
                return
            self.wrong.append(now)
        raise Refused("Wrong password." if PASSWORD else "This app was started without a password, so it can't be used.")


def amount(body, name, low, high, whole=False, optional=False):
    value = body.get(name)
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or whole and value != int(value):
        raise Refused(f"{name.replace('_', ' ').capitalize()} must be a {'whole ' if whole else ''}number.")
    if not low <= value <= high:
        raise Refused(f"{name.replace('_', ' ').capitalize()} must be from {low:g} to {high:,}.")
    return int(value) if whole else value


def line(body, name, longest=200, spaces=False, empty=False):
    value = body.get(name)
    value = value.strip() if isinstance(value, str) else None
    if value is None or len(value) > longest or not value.isprintable() or not value and not empty or not spaces and " " in value:
        raise Refused(f"Enter a valid {name.replace('_', ' ')}{'' if spaces else ', without spaces'}.")
    return value


def address(body, name="url", secure=False):
    value = line(body, name).rstrip("/")
    if "://" not in value:
        value = ("https://" if secure else "http://") + value
    try:
        parts = urlsplit(value)
        good = parts.scheme in ("https",) + (() if secure else ("http",)) and parts.hostname and (parts.port or 1)
    except ValueError:
        good = False
    if not good or parts.query or parts.fragment or parts.username:
        raise Refused(f"Enter a full address{' that starts with https://' if secure else ', like http://10.0.0.5:11434'}.")
    return value


def flag(body, name):
    if not isinstance(body.get(name), bool):
        raise Refused(f"{name} must be true or false.")
    return body[name]


class Api:
    """What the dashboard shows and changes"""

    def __init__(self, gateway, login):
        self.gateway, self.login = gateway, login
        self.db, self.catalog = gateway.db, gateway.catalog

    def status(self):
        gateway, db = self.gateway, self.db
        try:
            choice, problem = gateway.choice(), None
        except Refused as error:
            choice, problem = None, str(error)
        services = {}
        for name, info in SERVICES.items():
            saved, listed = self.catalog.service(name), self.catalog.lists[name]
            services[name] = {"name": info["name"], "about": info["about"], "site": info["site"], "own": bool(info.get("own")),
                              "key_saved": bool(saved.get("key")), "prices_time": listed["time"], "prices_error": listed["error"],
                              "builtin": bool(info.get("builtin")) and not listed["time"],
                              "own_settings": {k: v for k, v in saved.items() if k != "key"} if info.get("own") else None}
        local = gateway.setting("local", LOCAL)
        return {
            "on": gateway.on, "api_port": int(os.environ.get("PUBLIC_API_PORT") or API_PORT), "prices_from": PRICES_FROM,
            "problem": problem, "chosen": db.get("choice"),
            "choice": choice and {k: v for k, v in choice.items() if k not in ("key", "base")},
            "local": {**local, **{k: gateway.local[k] for k in ("ok", "error", "models", "loaded")}},
            "rules": gateway.setting("rules", RULES), "limits": gateway.setting("limits", LIMITS),
            "spent": {"day": db.spent(1), "month": db.spent(30)},
            "counts": {"local": db.count("local", 30), "cloud": db.count("cloud", 30)},
            "services": services, "clients": db.rows("SELECT id, name, key, cloud, used FROM clients ORDER BY id"),
            "recent": [{**row, "reason": REASONS.get(row["reason"]), "service": SERVICES.get(row["service"], {}).get("name")}
                       for row in db.rows("SELECT * FROM requests ORDER BY id DESC LIMIT 40")],
        }

    def widget(self):
        gateway, db = self.gateway, self.db
        try:
            service = gateway.choice()["name"]
        except Refused:
            service = "none chosen"
        values = [("Cloud", "On" if gateway.on else "Off", service), ("Spent", f"${db.spent(1):.2f}", "24 hours"),
                  ("Local", str(db.count("local", 1)), "requests"), ("Cloud", str(db.count("cloud", 1)), "requests")]
        return {"type": "four-stats", "refresh": "30s", "link": "", "items": [{"title": t, "text": x, "subtext": s} for t, x, s in values]}

    def save_service(self, body):
        name = body.get("service")
        if not isinstance(name, str) or name not in SERVICES:
            raise Refused("Unknown service.")
        info, saved = SERVICES[name], dict(self.catalog.service(name))
        if body.get("key") or not saved.get("key"):
            saved["key"] = line(body, "key", 500)
            if not saved["key"].isascii():
                raise Refused("Enter a valid key.")
        if name == "runpod_own":
            endpoint = line(body, "endpoint", 100)
            if not re.fullmatch(r"[A-Za-z0-9_-]+", endpoint):
                raise Refused("Enter the endpoint's ID, for example abc123xyz.")
            saved.update(endpoint=endpoint, base=f"https://api.runpod.ai/v2/{endpoint}/openai/v1", model=line(body, "model"),
                         hourly=amount(body, "hourly", 0.01, 100))
        elif name == "custom":
            saved.update(base=address(body, "base", secure=True), model=line(body, "model"),
                         **{"in": amount(body, "in", 0, 1000), "out": amount(body, "out", 0, 1000)})
        elif name == "pearl":
            self.catalog.refresh(name, saved["key"])  # also proves the key
        elif name == "openrouter":
            fetch(info["base"] + "/key", saved["key"])
        self.db.set("service_" + name, saved)

    def act(self, path, body):
        gateway, db = self.gateway, self.db
        if path == "/api/switch":
            gateway.switch(flag(body, "on"))
        elif path == "/api/local":
            url = address(body)
            old = gateway.setting("local", LOCAL)
            db.set("local", {"url": url, "context": amount(body, "context", 1024, 10_000_000, whole=True),
                             "seen": old["seen"] and old["url"] == url})
            gateway.check_local()
        elif path == "/api/service":
            self.save_service(body)
        elif path == "/api/service/remove":
            name = line(body, "service")
            if (db.get("choice") or {}).get("service") == name:
                gateway.switch(False)
            db.set("service_" + name, {})
        elif path == "/api/choose":
            service, model = line(body, "service"), line(body, "model")
            if not self.catalog.find(service, model):
                raise Refused("That model is no longer on offer.")
            db.set("choice", {"service": service, "model": model})
            try:
                gateway.choice()
            except Refused:
                gateway.switch(False)  # nothing usable is chosen, for example no key yet
        elif path == "/api/rules":
            db.set("rules", {**{name: flag(body, name) for name in ("long", "down", "busy")},
                             "busy_seconds": amount(body, "busy_seconds", 1, 600, whole=True)})
        elif path == "/api/limits":
            db.set("limits", {"day": amount(body, "day", 0, 10000), "month": amount(body, "month", 0, 100000),
                              "reply": amount(body, "reply", 256, 200000, whole=True)})
        elif path == "/api/client":
            gateway.add_client(line(body, "name", 40, spaces=True), flag(body, "cloud"))
        elif path == "/api/client/cloud":
            db.run("UPDATE clients SET cloud = ? WHERE id = ?", int(flag(body, "cloud")), amount(body, "id", 1, 2**53, whole=True))
        elif path == "/api/client/remove":
            db.run("DELETE FROM clients WHERE id = ?", amount(body, "id", 1, 2**53, whole=True))
        elif path == "/api/prices/refresh":
            self.catalog.refresh_all()
        elif path == "/api/test":
            out = Collected()
            gateway.test(out)
            answer = json.loads(out.data)["choices"][0].get("message") or {}
            return {"answer": str(answer.get("content") or "(only thinking, no text)").strip()[:200]}
        else:
            return None
        return {}


class Collected:
    """Keeps an answer instead of sending it"""
    started, start_values = False, {}

    def __init__(self):
        self.data = b""

    def start(self, *_):
        self.started = True

    def write(self, data):
        self.data += data


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 60

    def log_message(self, *args):
        pass

    def reply(self, code, body, kind="application/json", headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))),
                            ("Cache-Control", "no-store" if kind == "application/json" else "no-cache"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                            ("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
                            *headers):
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_body(self, longest):
        """The raw request, or None after answering that it is no good"""
        try:
            length = int(self.headers.get("Content-Length"))
        except (TypeError, ValueError):
            self.reply(411, {"error": "Send a Content-Length"})
            return None
        if not 0 <= length <= longest:
            self.reply(413, {"error": "Too big"})
            return None
        raw = self.rfile.read(length)
        return raw if len(raw) == length else None


def dashboard(api, login):
    class Dashboard(Handler):
        def do_GET(self):
            parts = urlsplit(self.path)
            path = parts.path
            if path == "/api/widget/stats":  # umbrelOS reads this without a login
                return self.reply(200, api.widget())
            if path.startswith("/api/"):
                if not login.valid(self.headers.get("Cookie")):
                    return self.reply(401, {"error": "Log in first."})
                if path == "/api/status":
                    return self.reply(200, api.status())
                return self.reply(404, {"error": "Not found"})
            file = os.path.realpath(os.path.join(PUBLIC, path.lstrip("/") or "index.html"))
            if not file.startswith(PUBLIC + os.sep) or not os.path.isfile(file):
                return self.reply(404, {"error": "Not found"})
            with open(file, "rb") as f:
                self.reply(200, f.read(), mimetypes.guess_type(file)[0] or "application/octet-stream")

        do_HEAD = do_GET

        def do_POST(self):
            # other sites can't send this type without the browser asking first
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "Send JSON"})
            raw = self.read_body(10000)
            if raw is None:
                return None
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self.reply(400, {"error": "Bad request"})
            path = urlsplit(self.path).path
            try:
                if path == "/api/login":
                    login.check(body.get("password"))
                    return self.reply(200, {}, headers=[("Set-Cookie", login.cookie())])
                if not login.valid(self.headers.get("Cookie")):
                    return self.reply(401, {"error": "Log in first."})
                if path == "/api/prices":
                    return self.reply(200, {"models": api.catalog.search(line(body, "text", 100, spaces=True, empty=True))[:80]})
                result = api.act(path, body)
            except (Refused, CloudError) as error:
                return self.reply(400, {"error": str(error)})
            if result is None:
                return self.reply(404, {"error": "Not found"})
            return self.reply(200, {**result, "status": api.status()})

    return Dashboard


class Out:
    """An answer on its way to the program that asked"""

    def __init__(self, handler):
        self.handler, self.started, self.start_values, self.kind = handler, False, {}, ""

    def start(self, code, kind, headers=None):
        self.started, self.kind = True, kind
        try:
            self.handler.send_response(code)
            for name, value in {"Content-Type": kind, "Cache-Control": "no-store", **(headers or {})}.items():
                self.handler.send_header(name, value)
            self.handler.end_headers()  # HTTP/1.0: the end of the answer is the end of the connection
        except OSError:
            raise ClientGone from None

    def write(self, data):
        try:
            self.handler.wfile.write(data)
            self.handler.wfile.flush()
        except OSError:
            raise ClientGone from None


READ = ("/v1/models", "/api/tags", "/api/ps", "/api/version")
LOCAL_ONLY = ("/api/show", "/api/generate", "/api/embed", "/api/embeddings", "/v1/completions", "/v1/embeddings")
CHAT = {"/v1/chat/completions": False, "/api/chat": True}


def endpoint(gateway):
    class Endpoint(Handler):
        def fail(self, code, text):
            path = urlsplit(self.path).path
            self.reply(code, {"error": {"message": text, "type": "gateway_error"}} if "/v1/" in path else {"error": text})

        def enter(self):
            """The client and the path it wants, or None after refusing"""
            path = urlsplit(self.path).path
            key = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            match = re.match(r"/k/([^/]+)(/.*)$", path)  # for programs that can't send a key
            if match:
                key, path = match.groups()
            client = gateway.client(key)
            if not client:
                self.fail(401, "This needs an access key from the Local AI Cloud Compute Gateway app.")
                return None
            return client, path

        def do_GET(self):
            if urlsplit(self.path).path == "/":
                return self.reply(200, b"Ollama is running", "text/plain")  # some programs look for this
            entered = self.enter()
            if not entered:
                return None
            path = entered[1]
            if path.rstrip("/") == "":
                return self.reply(200, b"Ollama is running", "text/plain")
            if path not in READ:
                return self.fail(404, "Not found")
            return self.remember(path, None, path)

        do_HEAD = do_GET

        def remember(self, path, raw, name):
            """Model lists still work while the local AI is off, so programs don't give up before they ask"""
            out = CollectedAnswer()
            try:
                gateway.to_local("GET" if raw is None else "POST", path, raw, out)
                if out.code == 200 and len(gateway.remembered) < 200:
                    gateway.remembered[name] = (out.data, out.kind)
                return self.reply(out.code, out.data, out.kind)
            except (LocalDown, Refused) as error:
                if name in gateway.remembered:
                    return self.reply(200, *gateway.remembered[name])
                return self.fail(502, str(error))

        def do_POST(self):
            entered = self.enter()
            if not entered:
                return None
            client, path = entered
            if path not in CHAT and path not in LOCAL_ONLY:
                return self.fail(403, "The gateway doesn't pass this on.")
            raw = self.read_body(LONGEST_REQUEST)
            if raw is None:
                return None
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self.fail(400, "Send a JSON object.")
            if path == "/api/show":
                return self.remember(path, raw, f"{path} {body.get('model') or body.get('name')}")
            out = Out(self)
            try:
                messages = body.get("messages")
                # an empty chat only loads the local model
                if path in CHAT and messages:
                    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
                        return self.fail(400, "messages must be a list of objects.")
                    gateway.chat(client, path, raw, body, CHAT[path], out)
                else:
                    gateway.to_local("POST", path, raw, out)
            except ClientGone:
                pass
            except (Refused, LocalDown, CloudError) as error:
                if not out.started:
                    return self.fail(502, str(error))
                try:  # the answer had begun: end it with the error, in the form the program expects
                    if "ndjson" in out.kind:
                        out.write(json.dumps({"error": str(error)}).encode() + b"\n")
                    elif "event-stream" in out.kind:
                        out.write(b"data: " + json.dumps({"error": {"message": str(error)}}).encode() + b"\n\n")
                except ClientGone:
                    pass
            return None

    return Endpoint


class CollectedAnswer(Collected):
    code, kind = 200, "application/json"

    def start(self, code, kind, headers=None):
        self.code, self.kind = code, kind


def serve(handler, port):
    server = http.server.ThreadingHTTPServer(("", port), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main():
    store = Store(DATA_DIR)
    gateway = Gateway(store, Catalog(store))
    login = Login(store)
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    serve(dashboard(Api(gateway, login), login), PORT)
    serve(endpoint(gateway), API_PORT)
    threading.Thread(target=gateway.run, daemon=True).start()
    print(f"[app] dashboard on port {PORT}, AI programs on port {API_PORT}", flush=True)
    stop.wait()


if __name__ == "__main__":
    main()
