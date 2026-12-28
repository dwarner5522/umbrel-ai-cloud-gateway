"""End to end against a stand-in Ollama and a stand-in cloud service. No real service is contacted and nothing is spent."""
import http.client
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import providers  # noqa: E402
import server  # noqa: E402
from convert import messages_from_ollama, tokens  # noqa: E402
from gateway import Gateway, Refused  # noqa: E402
from store import Store  # noqa: E402

server.PASSWORD = "secret"
MODEL = "Qwen/Qwen4-35B-A3B"


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, kind="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))


class FakeOllama(Fake):
    def do_GET(self):
        box = self.server.box
        self.send(200, {"/api/tags": {"models": [{"name": "qwen4:35b-a3b"}]}, "/v1/models": {"data": [{"id": "qwen4:35b-a3b"}]},
                        "/api/ps": {"models": box.get("loaded", [])}}.get(self.path, {}))

    def do_POST(self):
        box, body = self.server.box, self.body()
        box["seen"].append((self.path, body))
        time.sleep(box.get("wait", 0))
        if box.get("status"):
            return self.send(box["status"], {"error": box.get("error", "broken")})
        if self.path == "/api/chat":
            return self.send(200, b'{"message":{"role":"assistant","content":"local"},"done":false}\n'
                                  b'{"done":true,"prompt_eval_count":5,"eval_count":2}\n', "application/x-ndjson")
        return self.send(200, {"choices": [{"message": {"content": "local"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}})


class FakeCloud(Fake):
    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer cloud-key":
            return self.send(401, {"error": {"message": "Invalid API key"}})
        return self.send(200, {"data": [{"id": MODEL, "context_length": 1000000, "pricing": {
            "prompt": "0.00000004", "completion": "0.0000003", "input_cache_read": "0.000000003"}}]})

    def do_POST(self):
        box, body = self.server.box, self.body()
        box["seen"].append((self.path, body))
        if box.get("no_reasoning") and "reasoning_effort" in body:
            return self.send(400, {"error": {"message": "unknown field"}})
        if box.get("status"):
            return self.send(box["status"], {"error": {"message": "cloud-key is out of credit"}})
        usage = {"prompt_tokens": 100000, "completion_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 0}}
        call = [{"index": 0, "id": "x", "function": {"name": "add", "arguments": '{"a":'}}], [{"index": 0, "function": {"arguments": "1}"}}]
        if not body["stream"]:
            message = {"role": "assistant", "content": "cloud", "reasoning": "hm"}
            if box.get("tool"):
                message["tool_calls"] = [{"id": "x", "function": {"name": "add", "arguments": '{"a":1}'}}]
            return self.send(200, {"choices": [{"message": message, "finish_reason": "stop"}], "usage": usage})
        self.send_response(200)
        self.end_headers()
        def chunk(delta, finish=None):
            self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")
            self.wfile.flush()
        chunk({"content": "clo"})
        if box.get("hang"):
            box["hanging"].set()
            box["release"].wait(10)
            return None
        if box.get("drop"):
            return None
        chunk({"content": "ud"})
        if box.get("tool"):
            chunk({"tool_calls": call[0]})
            chunk({"tool_calls": call[1]})
        chunk({}, "stop")
        self.wfile.write(b"data: " + json.dumps({"choices": [], "usage": usage}).encode() + b"\n\ndata: [DONE]\n\n")
        return None


def start(handler, box=None):
    running = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    running.daemon_threads = True
    running.box = box
    threading.Thread(target=running.serve_forever, args=(0.02,), daemon=True).start()
    return running


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.ollama = start(FakeOllama, {"seen": []})
        self.cloud = start(FakeCloud, {"seen": [], "hanging": threading.Event(), "release": threading.Event()})
        base = providers.SERVICES["pearl"]["base"]
        providers.SERVICES["pearl"]["base"] = f"http://127.0.0.1:{self.cloud.server_port}/v1"
        self.addCleanup(providers.SERVICES["pearl"].update, base=base)
        self.db = Store(self.folder.name)
        self.gateway = Gateway(self.db, providers.Catalog(self.db))
        login = server.Login(self.db)
        self.api = server.Api(self.gateway, login)
        self.front = start(server.endpoint(self.gateway))
        self.page = start(server.dashboard(self.api, login))
        for running in (self.ollama, self.cloud, self.front, self.page):
            self.addCleanup(running.server_close)
            self.addCleanup(running.shutdown)
        self.addCleanup(self.cloud.box["release"].set)
        self.api.act("/api/local", {"url": f"127.0.0.1:{self.ollama.server_port}", "context": 4096})
        self.api.act("/api/client", {"name": "App", "cloud": True})
        self.key = self.db.one("SELECT key FROM clients")["key"]

    def ready(self):
        self.api.act("/api/service", {"service": "pearl", "key": "cloud-key"})
        self.api.act("/api/choose", {"service": "pearl", "model": MODEL})
        self.api.act("/api/switch", {"on": True})

    def ask(self, text="Hi", path="/v1/chat/completions", key=None, in_path=False, **more):
        key = key or self.key
        connection = http.client.HTTPConnection("127.0.0.1", self.front.server_port, timeout=15)
        connection.request("POST", f"/k/{key}{path}" if in_path else path,
                           json.dumps({"model": "qwen4:35b-a3b", "messages": [{"role": "user", "content": text}], **more}),
                           {"Content-Type": "application/json", **({} if in_path else {"Authorization": "Bearer " + key})})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    LONG = "word " * 5000  # about 7,000 tokens against a context of 4,096

    def last(self):
        return self.db.one("SELECT * FROM requests ORDER BY id DESC LIMIT 1")

    # ---- the local AI comes first ----

    def test_short_requests_stay_local(self):
        self.ready()
        for path in ("/v1/chat/completions", "/api/chat"):
            response, data = self.ask(path=path)
            self.assertEqual((response.status, response.getheader("X-Gateway-Route")), (200, "local"))
            self.assertIn(b"local", data)
        self.assertEqual(self.cloud.box["seen"], [])
        self.assertEqual((self.last()["tokens_in"], self.last()["tokens_out"], self.last()["cost"]), (5, 2, 0))

    def test_long_requests_use_the_cloud_and_are_paid(self):
        self.ready()
        response, data = self.ask(self.LONG)
        self.assertEqual(response.getheader("X-Gateway-Route"), "cloud")
        self.assertEqual(json.loads(data)["choices"][0]["message"]["content"], "cloud")
        self.assertEqual(self.cloud.box["seen"][-1][1]["model"], MODEL)
        self.assertAlmostEqual(self.last()["cost"], 100000 * 0.04 / 1e6 + 1000 * 0.3 / 1e6)
        self.assertEqual((self.last()["state"], self.last()["reason"]), ("done", "long"))

    def test_a_huge_reply_limit_alone_is_no_reason_to_pay(self):
        self.ready()
        self.assertEqual(self.ask(max_tokens=100000)[0].getheader("X-Gateway-Route"), "local")

    def test_the_context_really_loaded_counts(self):
        self.ready()
        self.api.act("/api/local", {"url": f"127.0.0.1:{self.ollama.server_port}", "context": 32768})
        self.assertEqual(self.ask(self.LONG)[0].getheader("X-Gateway-Route"), "local")
        self.ollama.box["loaded"] = [{"name": "qwen4:35b-a3b", "context_length": 4096}]
        self.gateway.check_local()
        self.assertEqual(self.ask(self.LONG)[0].getheader("X-Gateway-Route"), "cloud")
        # a program that sets its own context in Ollama's API decides for itself
        self.assertEqual(self.ask(self.LONG, "/api/chat", options={"num_ctx": 16384})[0].getheader("X-Gateway-Route"), "local")

    def test_local_failure_and_busy(self):
        self.ready()
        self.ollama.box["status"] = 500
        self.assertEqual(self.ask()[0].getheader("X-Gateway-Reason"), "down")
        self.api.act("/api/rules", {"long": True, "down": False, "busy": False, "busy_seconds": 1})
        self.assertEqual(self.ask()[0].status, 502)
        self.ollama.box.update(status=None, wait=2.5)
        self.api.act("/api/rules", {"long": True, "down": True, "busy": True, "busy_seconds": 1})
        first = threading.Thread(target=self.ask)
        first.start()
        time.sleep(0.3)
        self.assertEqual(self.ask()[0].getheader("X-Gateway-Reason"), "busy")
        first.join()

    def test_a_missing_local_model_is_an_error_not_a_bill(self):
        self.ready()
        self.ollama.box.update(status=404, error="model not found")
        self.assertEqual(self.ask()[0].status, 404)
        self.assertEqual(self.cloud.box["seen"], [])

    def test_the_local_ai_says_it_is_too_long(self):
        self.ready()
        self.ollama.box.update(status=400, error="the prompt is longer than the context length currently available to the model")
        self.assertEqual(self.ask()[0].getheader("X-Gateway-Reason"), "long")
        self.api.act("/api/switch", {"on": False})
        response, data = self.ask()
        self.assertEqual(response.status, 502)
        self.assertIn(b"Too long", data)
        self.ollama.box["error"] = "temperature must be a number"
        self.assertEqual(self.ask()[0].status, 400)

    def test_an_address_that_never_worked_does_not_spend(self):
        self.ready()
        self.api.act("/api/local", {"url": "127.0.0.1:9", "context": 4096})
        self.assertEqual(self.ask()[0].status, 502)
        self.assertEqual(self.cloud.box["seen"], [])

    def test_unreachable_after_it_worked(self):
        self.ready()
        connection = http.client.HTTPConnection("127.0.0.1", self.front.server_port)
        connection.request("GET", f"/k/{self.key}/api/tags")
        self.assertIn(b"qwen4", connection.getresponse().read())
        self.ollama.shutdown()
        self.ollama.server_close()
        self.assertEqual(self.ask()[0].getheader("X-Gateway-Reason"), "down")
        connection = http.client.HTTPConnection("127.0.0.1", self.front.server_port)
        connection.request("GET", f"/k/{self.key}/api/tags")
        self.assertIn(b"qwen4", connection.getresponse().read())

    # ---- off means off ----

    def test_off_means_no_cloud(self):
        self.ready()
        self.api.act("/api/switch", {"on": False})
        self.assertEqual(self.ask(self.LONG)[0].getheader("X-Gateway-Route"), "local")  # as without the gateway
        self.assertIn("switched off", self.last()["note"])
        self.ollama.box["status"] = 500
        response, data = self.ask()
        self.assertEqual(response.status, 502)
        self.assertIn(b"switched off", data)
        with self.assertRaises(Refused):
            self.api.act("/api/test", {})
        self.assertEqual(self.cloud.box["seen"], [])

    def test_switching_off_cuts_running_requests(self):
        self.ready()
        self.cloud.box["hang"] = True
        result = []
        thread = threading.Thread(target=lambda: result.append(self.ask(self.LONG, stream=True)))
        thread.start()
        self.assertTrue(self.cloud.box["hanging"].wait(5))
        began = time.monotonic()
        self.api.act("/api/switch", {"on": False})
        thread.join(5)
        self.assertLess(time.monotonic() - began, 3)
        self.assertIn(b"switch", result[0][1])
        self.assertEqual(self.last()["state"], "failed")
        self.assertGreater(self.last()["cost"], 0)

    def test_it_starts_off_and_needs_a_choice(self):
        self.assertFalse(self.gateway.on)
        with self.assertRaises(Refused):
            self.api.act("/api/switch", {"on": True})
        self.api.act("/api/choose", {"service": "pearl", "model": MODEL})
        with self.assertRaisesRegex(Refused, "API key"):
            self.api.act("/api/switch", {"on": True})

    def test_removing_the_key_or_choosing_a_service_without_one_switches_off(self):
        self.ready()
        self.api.act("/api/service/remove", {"service": "pearl"})
        self.assertFalse(self.gateway.on)
        self.ready()
        self.api.act("/api/choose", {"service": "runpod", "model": "glm-5.3"})
        self.assertFalse(self.gateway.on)

    # ---- access ----

    def test_keys(self):
        self.ready()
        self.assertEqual(self.ask(key="wrong")[0].status, 401)
        self.assertEqual(self.ask(in_path=True)[0].status, 200)
        self.api.act("/api/client", {"name": "Private", "cloud": False})
        private = self.db.one("SELECT key FROM clients WHERE name = 'Private'")["key"]
        self.assertEqual(self.ask(self.LONG, key=private)[0].getheader("X-Gateway-Route"), "local")
        self.assertEqual(self.cloud.box["seen"], [])

    def test_models_cannot_be_deleted_or_pulled(self):
        for path in ("/api/pull", "/api/delete", "/api/create"):
            self.assertEqual(self.ask(path=path)[0].status, 403)

    def test_dashboard_needs_the_password(self):
        def call(path, body=None, cookie=None):
            connection = http.client.HTTPConnection("127.0.0.1", self.page.server_port)
            connection.request("GET" if body is None else "POST", path, body and json.dumps(body),
                               {"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})})
            response = connection.getresponse()
            return response, json.loads(response.read())
        self.assertEqual(call("/api/status")[0].status, 401)
        self.assertEqual(call("/api/switch", {"on": True})[0].status, 401)
        self.assertEqual(call("/api/login", {"password": "no"})[0].status, 400)
        cookie = call("/api/login", {"password": "secret"})[0].getheader("Set-Cookie").split(";")[0]
        self.api.act("/api/service", {"service": "pearl", "key": "cloud-key"})
        response, status = call("/api/status", cookie=cookie)
        self.assertEqual(response.status, 200)
        self.assertNotIn("cloud-key", json.dumps(status))
        self.assertTrue(call("/api/prices", {"text": "qwen4 35b"}, cookie)[1]["models"])
        self.assertEqual(call("/api/widget/stats")[1]["type"], "four-stats")

    # ---- money ----

    def test_limits_hold_even_for_requests_at_the_same_time(self):
        self.ready()
        worst = self.gateway.worst_case(self.gateway.choice(), {"messages": [{"role": "user", "content": self.LONG}]}, 8192)
        self.api.act("/api/limits", {"day": worst * 2.5, "month": 10, "reply": 8192})
        self.cloud.box["hang"] = True
        threads = [threading.Thread(target=self.ask, args=(self.LONG,), kwargs={"stream": True}) for _ in range(6)]
        for thread in threads:
            thread.start()
        time.sleep(1.5)
        self.assertEqual(len(self.cloud.box["seen"]), 2)
        self.cloud.box["release"].set()
        for thread in threads:
            thread.join(5)

    def test_refused_requests_cost_nothing_and_keys_stay_secret(self):
        self.ready()
        self.cloud.box["status"] = 402
        self.assertEqual(self.ask(self.LONG)[0].getheader("X-Gateway-Route"), "local")
        failed = self.db.one("SELECT * FROM requests WHERE route = 'cloud'")
        self.assertEqual((failed["state"], failed["cost"]), ("failed", 0))
        self.assertIn("credit", failed["note"])
        self.assertNotIn("cloud-key", failed["note"])

    def test_a_broken_answer_is_reported_and_charged(self):
        self.ready()
        self.cloud.box["drop"] = True
        response, data = self.ask(self.LONG, "/api/chat")
        self.assertIn("error", json.loads(data.strip().split(b"\n")[-1]))
        self.assertGreater(self.last()["cost"], 0)

    def test_own_endpoint_is_priced_by_time(self):
        self.api.act("/api/service", {"service": "runpod_own", "key": "k", "endpoint": "abc", "model": MODEL, "hourly": 1.8})
        saved = self.db.get("service_runpod_own")
        self.assertEqual(saved["base"], "https://api.runpod.ai/v2/abc/openai/v1")
        choice = {**self.gateway.catalog.find("runpod_own", MODEL), "service": "runpod_own"}
        self.assertAlmostEqual(self.gateway.worst_case(choice, {}, 100), 0.3)
        row = self.db.insert("requests", time=time.time(), client="x", route="cloud", state="open", service="runpod_own", cost=0.3)
        self.gateway.settle(row, choice, time.monotonic() - 100, {"prompt_tokens": 9000, "completion_tokens": 1000}, 0, 0, True)
        self.assertAlmostEqual(self.last()["cost"], 0.05, 3)
        self.assertAlmostEqual(self.gateway.catalog.measured(), 5, 1)

    # ---- translation ----

    def test_streams(self):
        self.ready()
        _, data = self.ask(self.LONG, stream=True)
        self.assertTrue(data.endswith(b"data: [DONE]\n\n"))
        self.assertNotIn(b"usage", data)
        self.assertIn(b"usage", self.ask(self.LONG, stream=True, stream_options={"include_usage": True})[1])

    def test_ollama_programs(self):
        self.ready()
        self.cloud.box.update(tool=True, no_reasoning=True)
        for stream in (True, False):
            _, data = self.ask(self.LONG, "/api/chat", stream=stream, think=False, options={"num_predict": 50, "temperature": 0.3})
            lines = [json.loads(line) for line in data.strip().split(b"\n")]
            self.assertEqual("".join(line["message"]["content"] for line in lines), "cloud")
            self.assertTrue(lines[-1]["done"])
            self.assertEqual(lines[-1]["message"]["tool_calls"], [{"function": {"name": "add", "arguments": {"a": 1}}}])
            self.assertEqual(lines[-1]["prompt_eval_count"], 100000)
        sent = self.cloud.box["seen"][-1][1]
        self.assertEqual((sent["max_tokens"], sent["temperature"]), (50, 0.3))

    def test_tool_results_find_their_calls(self):
        result = messages_from_ollama([
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "a", "arguments": {"x": 1}}},
                                                                {"function": {"name": "b", "arguments": {}}}]},
            {"role": "tool", "tool_name": "b", "content": "B"}, {"role": "tool", "tool_name": "a", "content": "A"},
            {"role": "user", "content": "see", "images": ["iVBORw0"]}])
        self.assertEqual([m["tool_call_id"] for m in result[1:3]], ["call_2", "call_1"])
        self.assertEqual(result[0]["tool_calls"][0]["function"]["arguments"], '{"x": 1}')
        self.assertTrue(result[3]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_pictures_do_not_count_as_text(self):
        picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 1_000_000}}
        self.assertLess(tokens({"messages": [{"role": "user", "content": [picture]}]}), 2000)

    def test_prices_per_token_and_per_million(self):
        def parsed(**pricing):
            found = providers.parse_model({"id": "m", "pricing": pricing})
            return found and (found["in"], found["out"])
        self.assertEqual(parsed(prompt="0.00000004", completion="0.0000003"), (0.04, 0.3))
        self.assertEqual(parsed(input_tokens=0.06, output_tokens=0.36), (0.06, 0.36))
        self.assertEqual(parsed(prompt={"price_per_m_decimal": "0.057"}, completion={"price_per_m_decimal": "0.339"}), (0.057, 0.339))
        self.assertIsNone(parsed(prompt="-1", completion="-1"))
        self.assertIsNone(parsed())


if __name__ == "__main__":
    unittest.main()
