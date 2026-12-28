"use strict";

const $ = (id) => document.getElementById(id);
let status = null;
let models = null;
let editing = null; // the service whose form is open
let filled = false; // the settings are in the forms
let busy = 0;

const count = (n) => (n === null || n === undefined ? "–" : Number(n).toLocaleString("en-US"));
const money = (n) => (n === null || n === undefined ? "–" : n && n < 0.01 ? `$${n.toFixed(5)}` : `$${Number(n).toFixed(2)}`);
const price = (n) => (n === null || n === undefined ? "–" : n === 0 ? "free" : `$${Number(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })}`);
const time = (seconds) => new Date(seconds * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" });
const setText = (element, text) => { if (element.textContent !== String(text)) element.textContent = text; };

function make(tag, props = {}, ...children) {
	const element = Object.assign(document.createElement(tag), props);
	element.append(...children);
	return element;
}

function say(element, text, bad = false) {
	setText(element, text);
	element.classList.toggle("error", bad);
}

/* head: labels, those starting with "<" are aligned left. rows: { cells, chosen } with texts or elements */
function table(head, rows) {
	const left = head.map((label, i) => i > 0 && label.startsWith("<"));
	const row = (cells, tag, chosen) => make("tr", { className: chosen ? "chosen" : "" }, ...cells.map((cell, i) =>
		make(tag, { className: left[i] ? "left" : "" }, ...(Array.isArray(cell) ? cell : [cell]))));
	return make("div", { className: "scroll" }, make("table", {},
		make("thead", {}, row(head.map((label) => label.replace("<", "")), "th")),
		make("tbody", {}, ...rows.map(({ cells, chosen }) => row(cells, "td", chosen)))));
}

async function request(path, options) {
	const response = await fetch(path, { cache: "no-store", ...options });
	const data = await response.json();
	if (response.status === 401) showLogin();
	if (!response.ok) throw new Error(data.error || "That didn't work.");
	return data;
}

async function post(path, body = {}) {
	busy++;
	try {
		const data = await request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
		if (data.status) render(data.status);
		return data;
	} finally {
		busy--;
	}
}

/* Runs something the user asked for: the button waits, and the result line says how it went */
async function act(button, line, working, job) {
	if (button) button.disabled = true;
	say(line, working);
	try {
		say(line, (await job()) || "");
	} catch (error) {
		say(line, error.message, true);
	} finally {
		if (button) button.disabled = false;
	}
}

function showLogin() {
	$("login").hidden = false;
	$("app").hidden = true;
	setText($("pill"), "Locked");
	$("pill").dataset.tone = "";
}

function renderSwitch() {
	const { on, choice, problem, limits, spent } = status;
	$("switch").dataset.on = on;
	setText($("switch-title"), on ? "The gateway to the cloud is on" : "The gateway to the cloud is off");
	setText($("switch-button"), on ? "Turn off" : "Turn on");
	$("switch-button").classList.toggle("primary", !on);
	const until = choice ? `${choice.id} at ${choice.name}` : "the cloud";
	setText($("switch-text"), on
		? problem ? `Nothing can be sent: ${problem}` : `Your AI programs may use ${until} when your rules allow it, up to ${money(limits.day)} in 24 hours and ${money(limits.month)} in 30 days.`
		: `No AI program can use cloud services through this app. Your local AI keeps working.${problem ? ` To turn it on: ${problem}` : ""}`);
	setText($("spent-day"), money(spent.day));
	setText($("spent-month"), money(spent.month));
	setText($("count-local"), count(status.counts.local));
	setText($("count-cloud"), count(status.counts.cloud));
	setText($("pill"), on ? "Cloud on" : "Cloud off");
	$("pill").dataset.tone = on ? (problem ? "bad" : "good") : "";
}

function renderPrices() {
	const { choice, chosen, services } = status;
	setText($("choice"), choice
		? `Chosen: ${choice.id} at ${choice.name}, ${tokenPrice(choice)}.`
		: chosen ? `Chosen: ${chosen.model} at ${services[chosen.service].name}. ${status.problem}` : "Choose the model your AI programs get when the local one isn't enough.");
	$("test").hidden = !status.on || !choice;
	if (!models) return;
	const rows = models.map((m) => {
		const service = services[m.service];
		const mine = chosen && chosen.service === m.service && chosen.model === m.id;
		const button = make("button", { textContent: mine ? "Chosen" : "Use", disabled: mine });
		button.onclick = () => act(button, $("choice-result"), "Saving…", async () => {
			const was = status.on;
			const { status: now } = await post("/api/choose", { service: m.service, model: m.id });
			if (!now.services[m.service].key_saved) {
				openService(m.service);
				return `${service.name} needs an API key first. Enter it under Accounts.`;
			}
			return was && !now.on ? "Chosen. The gateway was turned off." : "Chosen.";
		});
		const name = [service.name];
		if (!service.key_saved) name.push(make("span", { className: "tag", textContent: "no key" }));
		const hourly = m.hourly !== undefined;
		const shown = hourly ? [m.measured ? `${price(m.measured)} measured` : "not measured yet", `$${m.hourly}/hour`] : [price(m.in), price(m.out)];
		const example = hourly ? (m.measured ? money(m.measured * 0.11) : "–") : money((m.in * 100 + m.out * 10) / 1000);
		return { chosen: mine, cells: [name, m.id, ...shown, example, m.context ? count(m.context) : "–", button] };
	});
	$("prices").replaceChildren(rows.length
		? table(["Service", "<Model", "In, $ per million", "Out, $ per million", "100K in + 10K out", "Context", ""], rows)
		: make("p", { className: "hint", textContent: "No model matches." }));
	const old = Object.values(services).filter((s) => s.builtin).map((s) => s.name);
	const failed = Object.values(services).filter((s) => s.prices_error).map((s) => s.name);
	const other = models.some((m) => m.service === "runpod" || m.service === "runpod_own") ? ""
		: "Runpod has no ready-made model that matches: search for GLM or Kimi to see its own, or run this model on your own Runpod endpoint (see Accounts).";
	setText($("prices-note"), [
		other,
		"Prices are per million tokens, cheapest first. OpenRouter shows its cheapest host; the app lets it pick one that costs up to twice that.",
		old.length ? `The prices of ${old.join(" and ")} are from ${status.prices_from}${old.includes("Pearl Research") ? "; Pearl's become live once you save a key" : ""}.` : "",
		failed.length ? `No current prices from ${failed.join(", ")}.` : ""].filter(Boolean).join(" "));
}

function tokenPrice(m) {
	return m.hourly !== undefined ? `$${m.hourly} per GPU hour` : `${price(m.in)} in and ${price(m.out)} out per million tokens`;
}

function openService(name) {
	const form = $("service-form");
	const service = status.services[name];
	editing = name;
	form.reset();
	form.hidden = false;
	setText($("service-title"), service.name);
	for (const element of form.querySelectorAll("[data-for]")) {
		const used = element.dataset.for.split(" ").includes(name);
		element.hidden = !used;
		const input = element.querySelector("input");
		if (input) {
			input.disabled = !used;
			input.required = used;
			if (used && service.own_settings[input.name] !== undefined) input.value = service.own_settings[input.name];
		}
	}
	form.elements.key.required = !service.key_saved;
	form.elements.key.placeholder = service.key_saved ? "saved; leave empty to keep it" : "";
	form.elements.key.focus();
}

function closeService() {
	editing = null;
	$("service-form").hidden = true;
	$("service-form").reset();
}

function renderServices() {
	$("services").replaceChildren(...Object.entries(status.services).map(([name, service]) => {
		const edit = make("button", { textContent: service.key_saved ? "Change" : "Add key", onclick: () => openService(name) });
		const buttons = [edit];
		if (service.key_saved) {
			const remove = make("button", { textContent: "Remove" });
			remove.onclick = () => act(remove, $("service-result"), "Removing…", async () => {
				await post("/api/service/remove", { service: name });
				loadPrices();
				return `The ${service.name} key was removed.`;
			});
			buttons.push(remove);
		}
		const about = make("p", { className: "hint" }, service.about ? `${service.about} ` : "");
		if (service.site) about.append(make("a", { href: service.site, target: "_blank", rel: "noopener noreferrer", textContent: "Get a key" }));
		return make("div", { className: "service" }, make("div", { className: "row" }, make("h3", { textContent: service.name + (service.key_saved ? " ✓" : "") }), ...buttons), about);
	}));
}

function renderLocal() {
	const { local } = status;
	const short = Object.entries(local.loaded).filter(([, context]) => context && context < local.context);
	say($("local-state"), local.ok
		? `Connected. Models: ${local.models.slice(0, 12).join(", ") || "none yet"}.${short.length ? ` ${short[0][0]} is loaded with a context of only ${count(short[0][1])} tokens, so longer requests count as too long. The command below raises it.` : ""}`
		: `${local.error}.`.replace("..", "."), !local.ok && Boolean(local.url));
	setText($("ollama-command"), "sudo mkdir -p /etc/systemd/system/ollama.service.d\n"
		+ `printf '[Service]\\nEnvironment="OLLAMA_HOST=0.0.0.0"\\nEnvironment="OLLAMA_CONTEXT_LENGTH=${local.context}"\\n' | sudo tee /etc/systemd/system/ollama.service.d/gateway.conf\n`
		+ "sudo systemctl daemon-reload && sudo systemctl restart ollama");
}

function renderClients() {
	const base = `http://${location.hostname}:${status.api_port}`;
	$("clients").replaceChildren(...status.clients.map((client) => {
		const cloud = make("button", { textContent: client.cloud ? "Keep local" : "Allow cloud" });
		cloud.onclick = () => act(cloud, $("client-result"), "Saving…", async () => { await post("/api/client/cloud", { id: client.id, cloud: !client.cloud }); });
		const remove = make("button", { textContent: "Remove" });
		remove.onclick = () => act(remove, $("client-result"), "Removing…", async () => { await post("/api/client/remove", { id: client.id }); });
		const address = (label, text) => make("span", { className: "address hint" }, `${label} `, make("code", { textContent: text }));
		return make("div", { className: "service" },
			make("div", { className: "row" }, make("h3", { textContent: client.name }),
				make("span", { className: "hint", textContent: `${client.cloud ? "Cloud allowed" : "Local only"}, ${client.used ? `last used ${time(client.used)}` : "not used yet"}` }), cloud, remove),
			address("OpenAI-style address:", `${base}/v1`), address("Key:", client.key),
			address("Ollama-style address, key included:", `${base}/k/${client.key}`));
	}));
}

function renderRecent() {
	const states = { open: "running", done: "", failed: "failed" };
	$("recent").replaceChildren(status.recent.length ? table(["When", "<Program", "<Answered by", "<Why", "In", "Out", "Cost"], status.recent.map((r) => ({ cells: [
		time(r.time), r.client, r.route === "cloud" ? `${r.service}: ${r.model}` : `Local: ${r.model}`,
		[r.reason, states[r.state], r.note].filter(Boolean).join(". ") || "–",
		count(r.tokens_in), count(r.tokens_out), r.route === "cloud" ? money(r.cost) : "–"] })))
		: make("p", { className: "hint", textContent: "Nothing yet." }));
}

/* Redraws a part only when its data changed, so buttons and selections survive the refresh */
const drawn = new Map();
function draw(name, data, job) {
	const now = JSON.stringify(data);
	if (drawn.get(name) === now) return;
	drawn.set(name, now);
	job();
}

function fill(form, values) {
	for (const input of form.elements) {
		if (!input.name) continue;
		if (input.type === "checkbox") input.checked = values[input.name];
		else input.value = values[input.name];
	}
}

function render(next) {
	status = next;
	$("login").hidden = true;
	$("app").hidden = false;
	renderSwitch();
	draw("prices", [status.choice, status.chosen, status.on, status.problem, status.services, models], renderPrices);
	draw("services", status.services, renderServices);
	draw("local", status.local, renderLocal);
	draw("clients", status.clients, renderClients);
	draw("recent", status.recent, renderRecent);
	if (!filled) {
		filled = true;
		fill($("local-form"), status.local);
		fill($("rules-form"), status.rules);
		fill($("limits-form"), status.limits);
		loadPrices();
	}
}

async function loadPrices() {
	try {
		models = (await post("/api/prices", { text: $("search").elements.text.value })).models;
		if (status) render(status);
	} catch (error) {
		say($("choice-result"), error.message, true);
	}
}

async function refresh() {
	if (!busy) {
		try {
			const next = await request("/api/status");
			if (!busy) render(next);
			$("offline").hidden = true;
		} catch (error) {
			$("offline").hidden = !(error instanceof TypeError || error instanceof SyntaxError);
		}
	}
	setTimeout(refresh, 5000);
}

function onSubmit(id, line, working, job) {
	$(id).addEventListener("submit", (event) => {
		event.preventDefault();
		act(event.submitter, line, working, () => job(event.target.elements));
	});
}

const number = (input) => (input.value === "" ? null : Number(input.value));

$("login").querySelector("form").addEventListener("submit", (event) => {
	event.preventDefault();
	const form = event.target;
	act(event.submitter, $("login").querySelector(".result"), "Logging in…", async () => {
		await post("/api/login", { password: form.elements.password.value });
		form.reset();
		filled = false;
		render(await request("/api/status"));
	});
});
$("switch-button").addEventListener("click", (event) => act(event.target, $("switch-result"), "", async () => { await post("/api/switch", { on: !status.on }); }));
onSubmit("search", $("choice-result"), "", loadPrices);
$("refresh").addEventListener("click", (event) => act(event.target, $("choice-result"), "Asking the services…", async () => {
	await post("/api/prices/refresh");
	await loadPrices();
	return "Prices refreshed.";
}));
$("test").addEventListener("click", (event) => act(event.target, $("choice-result"), "Waiting for the answer…", async () => {
	const { answer, status: now } = await post("/api/test");
	return `It works. ${now.choice.name} answered “${answer}” for ${money(now.recent[0].cost)}.`;
}));
onSubmit("service-form", $("service-result"), "Checking…", async (fields) => {
	const name = editing;
	const body = { service: name };
	for (const input of fields) if (input.name && !input.disabled) body[input.name] = input.type === "number" ? number(input) : input.value;
	await post("/api/service", body);
	closeService();
	loadPrices();
	return `${status.services[name].name} is saved.`;
});
$("service-cancel").addEventListener("click", closeService);
onSubmit("local-form", $("local-result"), "Checking…", async (fields) => {
	await post("/api/local", { url: fields.url.value, context: number(fields.context) });
	return status.local.ok ? "Saved. The local AI answers." : "Saved, but the local AI doesn't answer.";
});
onSubmit("rules-form", $("rules-result"), "Saving…", async (fields) => {
	await post("/api/rules", { long: fields.long.checked, down: fields.down.checked, busy: fields.busy.checked, busy_seconds: number(fields.busy_seconds) });
	return "Saved.";
});
onSubmit("limits-form", $("limits-result"), "Saving…", async (fields) => {
	await post("/api/limits", { day: number(fields.day), month: number(fields.month), reply: number(fields.reply) });
	return "Saved.";
});
onSubmit("client-form", $("client-result"), "Adding…", async (fields) => {
	await post("/api/client", { name: fields.name.value, cloud: fields.cloud.checked });
	$("client-form").reset();
	return "Added. Use its address and key in the program.";
});

$("search").elements.text.value = "Qwen4 35B A3B";
refresh();
