"""The cloud services: where they are, what they serve and what a token costs."""
import http.client
import json
import re
import ssl
import threading
import time
from urllib.parse import urlsplit

TLS = ssl.create_default_context()
PRICES_FROM = "2026-12-28"  # when the built-in price lists below were copied from the services' own pages


class CloudError(Exception):
    pass


def model(id, prompt, completion, cached=None, context=None, base=None):
    """Prices are US dollars per million tokens"""
    return {"id": id, "in": prompt, "out": completion, "cached": cached, "context": context, "base": base}


# https://pearlresearch.ai/pricing; replaced by the live list once a key is saved
PEARL = [
    model("Qwen/Qwen4-35B-A3B", 0.04, 0.3, 0.003), model("Qwen/Qwen3.8-27B", 0.1, 2, 0.02),
    model("deepseek-ai/DeepSeek-V4.1-Flash", 0.05, 0.3, 0.003), model("deepseek-ai/DeepSeek-V4-Pro-0813", 1.05, 3.2, 0.043),
    model("tencent/Hy4-flash", 0.04, 0.16, 0.0024), model("zai-org/GLM-5.3-Flash", 0.07, 0.24, 0.015),
    model("zai-org/GLM-5.3", 0.5, 1.5, 0.03), model("zai-org/GLM-5.4", 1.08, 3.4, 0.18),
]
# https://docs.runpod.io/model-apis/reference; Runpod publishes no machine-readable list
RUNPOD_API = "https://api.runpod.ai/v2/{}/openai/v1"
RUNPOD = [
    model("glm-5.3", 0.77, 2.42, 0.143, 262144, RUNPOD_API.format("b1dd8hy2hqo1nb")),
    model("kimi-k2.6", 0.95, 4, None, 262144, RUNPOD_API.format("moonshot-kimi")),
    model("kimi-k2.7-code", 0.95, 4, None, 262144, RUNPOD_API.format("moonshot-kimi")),
    model("kimi-k3.1-pro", 2, 10, None, 1000000, RUNPOD_API.format("moonshot-kimi")),
    model("kimi-k3", 3, 15, None, 1048576, RUNPOD_API.format("moonshot-kimi")),
    model("Qwen/Qwen3-32B-AWQ", 10, 10, None, None, RUNPOD_API.format("qwen3-32b-awq")),
]

SERVICES = {
    "pearl": {"name": "Pearl Research", "base": "https://inference.pearlresearch.ai/v1", "site": "https://platform.pearlresearch.ai",
              "needs_key_for_prices": True, "builtin": PEARL, "about": "Prepaid credits."},
    "runpod": {"name": "Runpod", "base": None, "site": "https://console.runpod.io", "builtin": RUNPOD, "static": True,
               "about": "Ready-made models, priced per token."},
    "runpod_own": {"name": "Runpod, your own endpoint", "base": None, "site": "https://console.runpod.io/serverless", "own": True,
                   "about": "Your own Serverless vLLM endpoint, for example with Qwen4-35B-A3B. Runpod bills it per second of GPU time, "
                            "so the token price is measured from your use."},
    "openrouter": {"name": "OpenRouter", "base": "https://openrouter.ai/api/v1", "site": "https://openrouter.ai",
                   "about": "One account for many services; it picks the cheapest one."},
    "deepinfra": {"name": "DeepInfra", "base": "https://api.deepinfra.com/v1/openai", "site": "https://deepinfra.com", "about": ""},
    "novita": {"name": "Novita", "base": "https://api.novita.ai/v3/openai", "site": "https://novita.ai", "about": ""},
    "chutes": {"name": "Chutes", "base": "https://llm.chutes.ai/v1", "site": "https://chutes.ai",
               "about": "Models ending in -TEE run in confidential hardware."},
    "custom": {"name": "Another service", "base": None, "site": None, "own": True,
               "about": "Any other OpenAI-compatible API. You enter its address and prices."},
}
OPENROUTER_MARGIN = 2  # OpenRouter may pick a dearer host than the cheapest one listed, up to this many times the price


def per_million(value):
    """Some services quote dollars per token, others per million. Real prices leave a wide gap between the two."""
    if value is None or isinstance(value, bool):
        return None
    value = float(value)
    if value < 0:
        raise ValueError("no fixed price")
    return round(value * 1e6 if value < 0.0005 else value, 6)


def parse_model(item):
    """One entry of a service's model list, or None if it is no chat model with a known price"""
    prices = item.get("pricing") or (item.get("metadata") or {}).get("pricing") or {}

    def price(*names):
        for name in names:
            value = prices.get(name)
            if isinstance(value, dict):  # Novita
                return float(value["price_per_m_decimal"])
            if value is not None:
                return per_million(value)
        return None

    try:
        prompt, completion = price("prompt", "input_tokens"), price("completion", "output_tokens")
        cached = price("input_cache_read", "cache_read_tokens")
        name = item["id"]
    except (KeyError, TypeError, ValueError):
        return None
    outputs = item.get("output_modalities") or (item.get("architecture") or {}).get("output_modalities") or ["text"]
    if prompt is None or completion is None or "text" not in outputs or name.endswith(":batch") or not isinstance(name, str):
        return None
    if re.search(r"embed|rerank|whisper|-asr|-tts", name, re.I):
        return None
    context = item.get("context_length") or item.get("context_size") or (item.get("metadata") or {}).get("context_length")
    return model(name, prompt, completion, cached, context if isinstance(context, int) else None)


def connect(url, timeout):
    parts = urlsplit(url)
    if parts.scheme == "https":
        connection = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=TLS)
    else:
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    return connection, parts.path.rstrip("/")


def fetch(url, key=None, timeout=20):
    connection, path = connect(url, timeout)
    headers = {"Accept": "application/json", "User-Agent": "ai-gateway"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read(20_000_000)
    except (OSError, http.client.HTTPException) as error:
        raise CloudError(f"No answer ({error}).") from None
    finally:
        connection.close()
    if response.status in (401, 403):
        raise CloudError("The service refused this API key.")
    if response.status != 200:
        raise CloudError(f"The service answered with error {response.status}.")
    try:
        return json.loads(body)
    except ValueError:
        raise CloudError("The service sent an answer that makes no sense.") from None


class Catalog:
    """Price lists, refreshed every few hours. Reading them sends no prompts."""

    def __init__(self, store, services=SERVICES):
        self.store, self.services = store, services
        self.lock = threading.Lock()
        self.lists = {name: {"models": info.get("builtin", []), "time": None, "error": None} for name, info in services.items()}

    def service(self, name):
        """The service's settings: API key, and address and prices for the ones you describe yourself"""
        return self.store.get("service_" + name, {})

    def refresh(self, name, key=None):
        info = self.services[name]
        if info.get("own") or info.get("static"):
            return
        key = key or self.service(name).get("key")
        if info.get("needs_key_for_prices") and not key:
            return
        try:
            data = fetch(info["base"] + "/models", key if info.get("needs_key_for_prices") else None)
            data = data.get("data") if isinstance(data, dict) else data
            found = [m for m in map(parse_model, data) if m] if isinstance(data, list) else []
            if not found:
                raise CloudError("The price list is empty.")
        except CloudError as error:
            with self.lock:
                self.lists[name]["error"] = str(error)
            raise
        with self.lock:
            self.lists[name] = {"models": found, "time": time.time(), "error": None}

    def refresh_all(self):
        def one(name):
            try:
                self.refresh(name)
            except CloudError:
                pass  # shown on the page
        threads = [threading.Thread(target=one, args=(name,), daemon=True) for name in self.services]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

    def measured(self):
        """What a million tokens has cost on your own endpoint, in and out together"""
        row = self.store.one("SELECT TOTAL(cost) AS cost, TOTAL(tokens_in + tokens_out) AS tokens FROM requests "
                             "WHERE service = 'runpod_own' AND state = 'done' AND tokens_in IS NOT NULL")
        return row["cost"] / row["tokens"] * 1e6 if row["tokens"] else None

    def models(self, name):
        info = self.services[name]
        if info.get("own"):
            own = self.service(name)
            if not own.get("model"):
                return []
            entry = model(own["model"], own.get("in"), own.get("out"), None, None, own["base"])
            if own.get("hourly") is not None:
                entry.update(hourly=own["hourly"], measured=self.measured())
            return [entry]
        with self.lock:
            return self.lists[name]["models"]

    def find(self, name, model_id):
        """The model with its address and price, or None"""
        if name not in self.services:
            return None
        found = next((m for m in self.models(name) if m["id"] == model_id), None)
        return found and {**found, "base": found["base"] or self.services[name]["base"]}

    def search(self, text):
        words = [re.sub(r"[^a-z0-9]", "", w) for w in text.lower().split()]
        rows = []
        for name in self.services:
            for entry in self.models(name):
                plain = re.sub(r"[^a-z0-9]", "", entry["id"].lower())
                if all(w in plain for w in words) or self.services[name].get("own"):
                    rows.append({**{k: v for k, v in entry.items() if k != "base"}, "service": name})
        return sorted(rows, key=lambda m: (m["in"] is None, (m["in"] or 0) * 10 + (m["out"] or 0)))
