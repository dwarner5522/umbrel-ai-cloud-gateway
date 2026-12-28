"""Decides where a request goes: the local AI first, a paid cloud service only when a rule says so and the switch is on."""
import http.client
import json
import re
import secrets
import socket
import threading
import time

from convert import ToOllama, cloud_body, text_size, tokens, wanted_reply
from providers import OPENROUTER_MARGIN, CloudError, connect

LOCAL = {"url": "", "context": 32768, "seen": False}
RULES = {"long": True, "down": True, "busy": False, "busy_seconds": 30}
LIMITS = {"day": 1.0, "month": 10.0, "reply": 8192}
OWN_LONGEST = 600  # seconds an answer from your own per-second endpoint may take
REASONS = {"long": "Too long for the local AI", "down": "Local AI not available", "busy": "Local AI busy", "test": "Your test"}


class Refused(Exception):
    pass


class LocalDown(Exception):
    """The local AI gave no usable answer, and nothing was passed on yet"""

    def __init__(self, text, reason="down"):
        super().__init__(text)
        self.reason = reason


class NotSent(CloudError):
    """Nothing reached the service"""


class ClientGone(Exception):
    pass


def model_name(name):
    return name if ":" in str(name) else f"{name}:latest"


def cut(sock):
    """Ends a request another thread is waiting on"""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class Gateway:
    def __init__(self, store, catalog):
        self.db, self.catalog = store, catalog
        self.lock = threading.Lock()
        self.open_cloud = {}
        self.local = {"ok": False, "error": "Not checked yet", "kind": None, "models": [], "loaded": {}}
        self.remembered = {}  # model lists, for when the local AI is off
        self.slot = threading.Semaphore(1)

    # ---- settings ----

    def setting(self, name, default):
        return {**default, **self.db.get(name, {})}

    @property
    def on(self):
        return bool(self.db.get("on", False))

    def choice(self):
        """The chosen cloud model with its price, or why there is none"""
        chosen = self.db.get("choice")
        if not chosen:
            raise Refused("Choose a cloud service first.")
        info = self.catalog.services.get(chosen["service"])
        found = info and self.catalog.find(chosen["service"], chosen["model"])
        if not found:
            raise Refused("The chosen cloud model is no longer on offer. Choose another one.")
        settings = self.catalog.service(chosen["service"])
        if not settings.get("key"):
            raise Refused(f"Enter your {info['name']} API key first.")
        if found.get("hourly") is None and (found["in"] is None or found["out"] is None):
            raise Refused("The price of the chosen model is unknown.")
        return {**found, "service": chosen["service"], "name": info["name"], "key": settings["key"]}

    def switch(self, on):
        if on:
            self.choice()
            self.db.set("on", True)
            return
        with self.lock:  # no request can slip in between: they check the switch under this lock
            self.db.set("on", False)
            running = list(self.open_cloud.values())
        for sock in running:
            cut(sock)

    # ---- the local AI ----

    def check_local(self):
        settings = self.setting("local", LOCAL)
        url = settings["url"]
        if not url:
            self.local = {"ok": False, "error": "Not set up yet", "kind": None, "models": [], "loaded": {}}
            return
        try:
            try:
                names = [m["name"] for m in self.ask_local(url, "/api/tags")["models"]]
                loaded = {m["name"]: m.get("context_length") for m in self.ask_local(url, "/api/ps").get("models") or []}
                kind = "ollama"
            except (LocalDown, KeyError, TypeError) as error:
                if isinstance(error, LocalDown) and "status" not in str(error):
                    raise
                names, loaded, kind = [m["id"] for m in self.ask_local(url, "/v1/models")["data"]], {}, "openai"
        except LocalDown as error:
            self.local = {**self.local, "ok": False, "error": str(error), "loaded": {}}
            return
        except (KeyError, TypeError, AttributeError):
            self.local = {**self.local, "ok": False, "error": "This address answers, but not like an AI server.", "loaded": {}}
            return
        if self.setting("local", LOCAL)["url"] != url:
            return  # changed meanwhile
        self.local = {"ok": True, "error": None, "kind": kind, "models": names, "loaded": loaded}
        if not settings["seen"]:
            self.db.set("local", {**settings, "seen": True})

    def ask_local(self, url, path):
        connection, base = connect(url, 5)
        try:
            connection.request("GET", base + path)
            response = connection.getresponse()
            data = response.read(5_000_000)
            if response.status != 200:
                raise LocalDown(f"The local AI answered with status {response.status}.")
            return json.loads(data)
        except (OSError, http.client.HTTPException) as error:
            raise LocalDown(f"Can't reach the local AI ({error}).") from None
        except ValueError:
            raise LocalDown("The local AI answered with status 200, but not with JSON.") from None
        finally:
            connection.close()

    def local_context(self, body, ollama):
        """How many tokens the local model can really take for this request"""
        if ollama:
            asked = (body.get("options") or {}).get("num_ctx") if isinstance(body.get("options"), dict) else None
            if isinstance(asked, int) and asked > 0:
                return asked
        limit = self.setting("local", LOCAL)["context"]
        loaded = self.local["loaded"].get(model_name(body.get("model")))
        return min(limit, loaded) if loaded else limit

    def too_long(self, body, ollama):
        context = self.local_context(body, ollama)
        # programs often ask for a huge longest reply; that alone is no reason to pay
        return tokens(body) + min(wanted_reply(body) or 1024, context // 8) > context

    def to_local(self, method, path, raw, out):
        """Passes a request to the local AI and its answer back as it comes. Raises LocalDown before anything was sent."""
        settings = self.setting("local", LOCAL)
        if not settings["url"]:
            raise LocalDown("No local AI is set up in the gateway.")
        connection, base = connect(settings["url"], 5)
        try:
            try:
                connection.connect()
                connection.sock.settimeout(900)  # loading a big model takes a while
                connection.request(method, base + path, raw, {"Content-Type": "application/json"} if raw is not None else {})
                response = connection.getresponse()
            except (OSError, http.client.HTTPException) as error:
                raise LocalDown(f"Can't reach the local AI ({error}).") from None
            kind = response.getheader("Content-Type") or "application/json"
            if response.status >= 400:
                data = response.read(100_000)
                if response.status >= 500:
                    raise LocalDown(f"The local AI failed: {data[:200].decode(errors='replace')}")
                # Ollama: "the prompt is longer than the context length…", llama.cpp: "exceeds the available context size"
                if response.status == 400 and re.search(rb"(longer than|exceed)[^\"]{0,40}context", data):
                    raise LocalDown("Too long for the local AI.", "long")
                out.start(response.status, kind)
                out.write(data)
                return None
            tail = b""
            out.start(200, kind, {"X-Gateway-Route": "local"})
            while True:
                try:
                    data = response.read1(65536)
                except (OSError, http.client.HTTPException) as error:
                    raise Refused(f"The local AI stopped in the middle of its answer ({error}).") from None
                if not data:
                    break
                out.write(data)
                tail = (tail + data)[-200_000:]
            return tail
        finally:
            connection.close()

    # ---- the cloud ----

    def worst_case(self, choice, body, reply):
        """The most a request can cost. The estimate of its tokens errs high."""
        if choice.get("hourly") is not None:
            return choice["hourly"] / 3600 * OWN_LONGEST
        margin = OPENROUTER_MARGIN if choice["service"] == "openrouter" else 1
        return (tokens(body, 2.5) * choice["in"] + reply * choice["out"]) / 1e6 * margin

    def reserve(self, client, reason, choice, body, reply):
        """Books the highest possible cost before anything is sent, so requests at the same time can't pass a limit together"""
        limits = self.setting("limits", LIMITS)
        cost = self.worst_case(choice, body, reply)
        with self.lock:
            if not self.on:
                raise Refused("The gateway is switched off, so no cloud service was used.")
            if not client["cloud"]:
                raise Refused(f"“{client['name']}” may not use cloud services.")
            for name, days, label in (("day", 1, "24-hour"), ("month", 30, "30-day")):
                if self.db.spent(days) + cost > limits[name]:
                    raise Refused(f"This request could pass your {label} spending limit of ${limits[name]:g}.")
            return self.db.insert("requests", time=time.time(), client=client["name"], route="cloud", state="open", reason=reason,
                                  service=choice["service"], model=choice["id"], cost=cost)

    def send_cloud(self, row, choice, body):
        """Sends the request; the connection can be cut by the switch from here on"""
        connection, base = connect(choice["base"], 20)
        try:
            try:
                connection.connect()
            except OSError as error:
                raise NotSent(f"Can't reach {choice['name']} ({error}).") from None
            connection.sock.settimeout(300)
            with self.lock:
                if not self.on:
                    raise NotSent("The gateway was switched off.")
                self.open_cloud[row] = connection.sock  # http.client forgets it when the service closes after its answer
            connection.request("POST", base + "/chat/completions", json.dumps(body).encode(), {
                "Content-Type": "application/json", "Authorization": "Bearer " + choice["key"], "User-Agent": "ai-gateway"})
            return connection, connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            raise CloudError("The gateway was switched off." if not self.on else f"No answer from {choice['name']} ({error}).") from None
        except CloudError:
            connection.close()
            raise

    def settle(self, row, choice, began, usage, sent_in, sent_out, complete):
        """Replaces the reserved amount by the real cost"""
        tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
        known = isinstance(tokens_in, int) and isinstance(tokens_out, int)
        if choice.get("hourly") is not None:
            cost = (time.monotonic() - began) * choice["hourly"] / 3600
        elif isinstance(usage.get("cost"), (int, float)) and choice["service"] == "openrouter":
            cost = usage["cost"]
        elif known:
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            cached = min(cached, tokens_in) if choice["cached"] is not None else 0
            cost = ((tokens_in - cached) * choice["in"] + cached * (choice["cached"] or 0) + tokens_out * choice["out"]) / 1e6
        elif sent_out:  # cut off before the service said what it used: estimate high
            cost = (sent_in * choice["in"] + sent_out / 2.5 * choice["out"]) / 1e6
        else:
            cost = None  # nothing known: the reserved amount stays
        values = {"state": "done" if complete else "failed", "tokens_in": tokens_in if known else None,
                  "tokens_out": tokens_out if known else None}
        if cost is not None:
            values["cost"] = cost
        self.db.update("requests", row, **values)

    def to_cloud(self, client, reason, body, ollama, out):
        """Raises Refused or CloudError as long as nothing was passed on"""
        choice = self.choice()
        cap = self.setting("limits", LIMITS)["reply"]
        reply = min(wanted_reply(body) or cap, cap)
        row = self.reserve(client, reason, choice, body, reply)
        stream = bool(body.get("stream", ollama))  # Ollama streams unless told not to
        request = {**cloud_body(body, ollama), "model": choice["id"], "max_tokens": reply, "stream": stream}
        if stream:
            request["stream_options"] = {"include_usage": True}
        if choice["service"] == "openrouter":
            request["provider"] = {"sort": "price", "data_collection": "deny", "max_price": {
                "prompt": choice["in"] * OPENROUTER_MARGIN, "completion": choice["out"] * OPENROUTER_MARGIN}}
        began, connection, note = time.monotonic(), None, None
        progress = {"usage": {}, "out": 0, "complete": False}
        billed = free = False
        try:
            connection, response = self.send_cloud(row, choice, request)
            if response.status in (400, 422) and "reasoning_effort" in request:  # not every service knows this field
                response.read(100_000)
                connection.close()
                del request["reasoning_effort"]
                connection, response = self.send_cloud(row, choice, request)
            if response.status != 200:
                free = True  # services don't bill refused requests
                raise CloudError(self.explain(response, choice))
            billed = True
            out.start_values = {"X-Gateway-Route": "cloud", "X-Gateway-Reason": reason, "X-Gateway-Service": choice["service"]}
            deadline = began + OWN_LONGEST if choice.get("hourly") is not None else None
            if stream:
                self.pass_stream(response, body, ollama, choice, out, progress, deadline)
            else:
                self.pass_whole(response, ollama, choice, out, progress)
        except ClientGone:
            note = "The program hung up"
            raise
        except (OSError, ValueError, AttributeError, http.client.HTTPException) as error:
            # a connection cut from another thread can surface as any of these
            note = "Stopped by the switch" if not self.on else "The connection broke"
            raise CloudError(f"{note}." if not self.on else f"The answer from {choice['name']} broke off ({error}).") from None
        except CloudError as error:
            note, free = str(error), free or isinstance(error, NotSent)
            raise
        finally:
            with self.lock:
                self.open_cloud.pop(row, None)
            if connection:
                connection.close()
            if billed:
                self.settle(row, choice, began, progress["usage"], tokens(body, 2.5), progress["out"], progress["complete"])
            elif free:
                self.db.update("requests", row, state="failed", cost=0)
            else:  # it may have reached the service, so the reserved amount stays
                self.db.update("requests", row, state="failed")
            if note:
                self.db.update("requests", row, note=note[:200])

    def explain(self, response, choice):
        try:
            data = json.loads(response.read(100_000))
            error = data.get("error", data)
            text = error.get("message") if isinstance(error, dict) else str(error)
        except (ValueError, AttributeError, OSError, http.client.HTTPException):
            text = ""
        known = {401: "the API key was refused", 402: "your credit there has run out", 404: "the model was not found",
                 429: "too many requests right now"}.get(response.status, f"error {response.status}")
        text = re.sub(r"\s+", " ", str(text or "")).replace(choice["key"], "…")[:160]
        return f"{choice['name']}: {known}{f' ({text})' if text else ''}."

    def pass_stream(self, response, body, ollama, choice, out, progress, deadline):
        convert = ToOllama(choice["id"])
        asked_usage = bool((body.get("stream_options") or {}).get("include_usage")) if isinstance(body.get("stream_options"), dict) else False
        out.start(200, "application/x-ndjson" if ollama else "text/event-stream", out.start_values)
        while True:
            if deadline and time.monotonic() > deadline:
                raise CloudError("Your own endpoint took too long.")
            line = response.readline(5_000_000)
            if not line:
                break
            if not line.startswith(b"data:"):
                continue  # blank lines and keep-alive comments
            data = line[5:].strip()
            if data == b"[DONE]":
                progress["complete"] = True
                break
            chunk = json.loads(data)
            if chunk.get("error"):
                error = chunk["error"]
                raise CloudError(f"{choice['name']}: {str(error.get('message') if isinstance(error, dict) else error)[:200]}")
            if chunk.get("usage"):
                progress["usage"] = chunk["usage"]
            choices = chunk.get("choices") or []
            progress["out"] += sum(text_size(c.get("delta"))[0] for c in choices)
            if any(c.get("finish_reason") for c in choices):
                progress["complete"] = True
            if ollama:
                piece = convert.piece(chunk)
                if piece:
                    out.write(json.dumps(piece).encode() + b"\n")
            elif choices or asked_usage:
                out.write(b"data: " + data + b"\n\n")
        if not progress["complete"]:
            if not self.on:
                raise CloudError("Stopped by the switch.")
            raise CloudError(f"The answer from {choice['name']} broke off.")
        if ollama:
            out.write(json.dumps(convert.last(convert.tool_calls())).encode() + b"\n")
        else:
            out.write(b"data: [DONE]\n\n")

    def pass_whole(self, response, ollama, choice, out, progress):
        data = response.read(50_000_000)
        answer = json.loads(data)
        progress["usage"], progress["out"] = answer.get("usage") or {}, len(data)
        if not answer.get("choices"):
            raise CloudError(f"{choice['name']} sent no answer.")
        progress["complete"] = True
        if ollama:
            convert = ToOllama(choice["id"])
            piece = convert.piece(answer)
            message = {k: v for k, v in (piece or {"message": {}})["message"].items() if k != "role"}
            data = json.dumps(convert.last({**message, **convert.tool_calls()})).encode()
        out.start(200, "application/json", out.start_values)
        out.write(data)

    # ---- both together ----

    def chat(self, client, path, raw, body, ollama, out):
        rules, reason, problem = self.setting("rules", RULES), None, None
        settings = self.setting("local", LOCAL)
        row = None
        if rules["long"] and self.too_long(body, ollama):
            reason = "long"
        waited = False
        if not reason and rules["busy"]:
            waited = self.slot.acquire(timeout=rules["busy_seconds"])
            reason = None if waited else "busy"
        try:
            if not reason:
                try:
                    return self.count_local(client, path, raw, body, out)
                except LocalDown as error:
                    problem, reason = error, error.reason
                    # an address that never worked is a mistake in the settings, not a reason to pay
                    if not rules[reason] or reason == "down" and not settings["seen"]:
                        raise Refused(str(error)) from None
        finally:
            if waited:
                self.slot.release()
        try:
            return self.to_cloud(client, reason, body, ollama, out)
        except (Refused, CloudError) as error:
            if out.started:
                raise
            if problem:
                raise Refused(f"{problem} Cloud: {error}") from None
            try:  # the local AI does what it can, as it would without the gateway
                return self.count_local(client, path, raw, body, out, str(error))
            except LocalDown as down:
                raise Refused(f"{down} Cloud: {error}") from None

    def count_local(self, client, path, raw, body, out, note=None):
        began = time.time()
        tail = self.to_local("POST", path, raw, out)
        if tail is not None:
            numbers = [re.findall(rb'"(?:%s)"\s*:\s*(\d+)' % names, tail) for names in
                       (b"prompt_eval_count|prompt_tokens", b"eval_count|completion_tokens")]
            self.db.insert("requests", time=began, client=client["name"], route="local", state="done", model=str(body.get("model"))[:200],
                           tokens_in=int(numbers[0][-1]) if numbers[0] else None,
                           tokens_out=int(numbers[1][-1]) if numbers[1] else None, note=note and note[:200])

    def test(self, out):
        """A tiny paid request, through the same checks as every other"""
        self.to_cloud({"name": "Test", "cloud": True}, "test", {
            "messages": [{"role": "user", "content": "Reply with the single word OK."}], "max_tokens": 200, "stream": False}, False, out)

    # ---- clients ----

    def add_client(self, name, cloud):
        self.db.insert("clients", name=name, key="gw-" + secrets.token_hex(16), cloud=int(cloud))

    def client(self, key):
        found = key and self.db.one("SELECT * FROM clients WHERE key = ?", key)
        if found and time.time() - (found["used"] or 0) > 60:
            self.db.update("clients", found["id"], used=time.time())
        return found

    # ---- upkeep ----

    def run(self):
        prices = 0
        while True:
            try:
                self.check_local()
                if time.monotonic() - prices > 6 * 3600 or not prices:
                    prices = time.monotonic()
                    self.db.prune()
                    self.catalog.refresh_all()
            except Exception as error:  # upkeep must go on
                print(f"[app] {type(error).__name__}: {error}", flush=True)
            time.sleep(20)
