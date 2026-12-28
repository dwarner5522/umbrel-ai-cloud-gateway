"""Translates between Ollama's own chat API and the OpenAI one that every cloud service speaks."""
import json
import time

IMAGE_TYPES = (("iVBOR", "png"), ("R0lG", "gif"), ("UklGR", "webp"))
CLOUD_FIELDS = ("messages", "temperature", "top_p", "stop", "seed", "tools", "tool_choice", "parallel_tool_calls", "response_format",
                "presence_penalty", "frequency_penalty", "reasoning_effort")


def text_size(value):
    """Bytes of text in a request, without its images, and the number of images"""
    if isinstance(value, str):
        return (0, 1) if value.startswith("data:image/") else (len(value.encode("utf-8", "replace")), 0)
    if isinstance(value, dict):
        size = images = 0
        for name, item in value.items():
            if name == "images" and isinstance(item, list):
                images += len(item)
                continue
            more, pictures = text_size(item)
            size, images = size + len(name) + more, images + pictures
        return size, images
    if isinstance(value, list):
        parts = [text_size(item) for item in value]
        return sum(p[0] for p in parts), sum(p[1] for p in parts)
    return 4, 0


def tokens(body, bytes_per_token=3.5):
    size, images = text_size([body.get("messages"), body.get("tools")])
    return int(size / bytes_per_token) + images * 1500


def whole(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def wanted_reply(body):
    """The longest reply the program asked for, if it said so"""
    options = body.get("options") if isinstance(body.get("options"), dict) else {}
    return whole(body.get("max_completion_tokens")) or whole(body.get("max_tokens")) or whole(options.get("num_predict"))


def messages_from_ollama(messages):
    result, waiting, count = [], [], 0
    for message in messages:
        role, content = message.get("role"), message.get("content") or ""
        if role == "tool":
            name = message.get("tool_name") or message.get("name")
            match = next((c for c in waiting if c[1] == name), waiting[0] if waiting else None)
            if match:
                waiting.remove(match)
            result.append({"role": "tool", "tool_call_id": match[0] if match else "call_0", "content": content})
            continue
        entry = {"role": role, "content": content}
        if message.get("images"):
            entry["content"] = [{"type": "text", "text": content}] + [
                {"type": "image_url", "image_url": {"url": "data:image/%s;base64,%s" % (
                    next((kind for start, kind in IMAGE_TYPES if image.startswith(start)), "jpeg"), image)}}
                for image in message["images"]]
        if message.get("tool_calls"):
            entry["tool_calls"], waiting = [], []
            for call in message["tool_calls"]:
                function = call.get("function") or {}
                count += 1
                waiting.append((f"call_{count}", function.get("name")))
                arguments = function.get("arguments")
                entry["tool_calls"].append({"id": f"call_{count}", "type": "function", "function": {
                    "name": function.get("name"),
                    "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments or {})}})
        result.append(entry)
    return result


def cloud_body(body, ollama):
    """The request as the cloud gets it: known fields only"""
    if not ollama:
        return {name: body[name] for name in CLOUD_FIELDS if body.get(name) is not None}
    options = body.get("options") if isinstance(body.get("options"), dict) else {}
    result = {"messages": messages_from_ollama(body["messages"])}
    for name in ("temperature", "top_p", "stop", "seed", "presence_penalty", "frequency_penalty"):
        if options.get(name) is not None:
            result[name] = options[name]
    if body.get("tools"):
        result["tools"] = body["tools"]
    if body.get("format") == "json":
        result["response_format"] = {"type": "json_object"}
    elif isinstance(body.get("format"), dict):
        result["response_format"] = {"type": "json_schema", "json_schema": {"name": "reply", "schema": body["format"]}}
    think = body.get("think")
    if think is False:
        result["reasoning_effort"] = "none"
    elif isinstance(think, str):
        result["reasoning_effort"] = think
    return result


class ToOllama:
    """Turns an OpenAI answer, whole or in pieces, into Ollama's"""

    def __init__(self, model):
        self.model, self.started = model, time.monotonic()
        self.calls, self.finish, self.usage = {}, "stop", {}

    def line(self, message, **more):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return {"model": self.model, "created_at": now, "message": {"role": "assistant", "content": "", **message}, "done": False, **more}

    def piece(self, chunk):
        """One streamed chunk: a line to pass on, or None"""
        self.usage = chunk.get("usage") or self.usage
        message = {}
        for choice in (chunk.get("choices") or [])[:1]:
            delta = choice.get("delta") or choice.get("message") or {}
            self.finish = choice.get("finish_reason") or self.finish
            thinking = delta.get("reasoning") or delta.get("reasoning_content")
            if thinking:
                message["thinking"] = thinking
            if delta.get("content"):
                message["content"] = delta["content"]
            for position, call in enumerate(delta.get("tool_calls") or []):
                known = self.calls.setdefault(call.get("index", position), {"name": "", "arguments": ""})
                function = call.get("function") or {}
                known["name"] = known["name"] or function.get("name") or ""
                known["arguments"] += function.get("arguments") or ""
        return self.line(message) if message else None

    def tool_calls(self):
        result = []
        for _, call in sorted(self.calls.items()):
            try:
                arguments = json.loads(call["arguments"] or "{}")
            except ValueError:
                arguments = {}
            result.append({"function": {"name": call["name"], "arguments": arguments if isinstance(arguments, dict) else {}}})
        return {"tool_calls": result} if result else {}

    def last(self, message=None):
        took = int((time.monotonic() - self.started) * 1e9)
        return self.line(message or {}, done=True, done_reason="length" if self.finish == "length" else "stop", total_duration=took,
                         load_duration=0, prompt_eval_count=self.usage.get("prompt_tokens") or 0, prompt_eval_duration=0,
                         eval_count=self.usage.get("completion_tokens") or 0, eval_duration=took) | {"done": True}
