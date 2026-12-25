"""HTTP server: eval test-hooks (exact paths), ops console APIs, chat APIs.

Standard-library only -- `python run.py` works anywhere with Python 3.11+,
no pip install needed.  Eval hooks are gated by the ENABLE_EVAL_HOOKS env
flag (default on, so the automated tests work out of the box; set to
"0"/"false" to disable them on a public deployment).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .agent import Agent, normalise_lang
from .store import Store, add_message, add_timeline, mask_pii, now_iso
from .tms_client import DEFAULT_BASE_URL, TMSClient, TMSClientError

BASE_URL = (os.environ.get("TMS_BASE_URL") or os.environ.get("TMS_API_BASE")
            or os.environ.get("TMS_SANDBOX_URL") or os.environ.get("TMS_URL")
            or DEFAULT_BASE_URL)
DEFAULT_KEY = os.environ.get("TMS_API_KEY", "")
ENABLE_EVAL = os.environ.get("ENABLE_EVAL_HOOKS", "1").lower() not in ("0", "false", "no", "off")

store = Store()
agent = Agent()
_clients = {}          # conversation_id -> (api_key, base_url) in-memory only, never persisted/logged
_clients_lock = threading.Lock()
_client_cache = {}     # (base_url, api_key) -> TMSClient: one rate-limit bucket per TMS key
_reminder_threads = {}


def make_client(api_key=None, base_url=None):
    base = base_url or BASE_URL
    key = api_key or DEFAULT_KEY
    cache_key = (base, key)
    with _clients_lock:
        if cache_key not in _client_cache:
            _client_cache[cache_key] = TMSClient(base_url=base, api_key=key)
        return _client_cache[cache_key]


def client_for(conv, api_key=None):
    key, base = api_key, None
    if not key:
        with _clients_lock:
            stored = _clients.get(conv["id"])
        if isinstance(stored, tuple):
            key, base = stored
        else:
            key = stored
    return make_client(key, base_url=base) if (key or DEFAULT_KEY) else None


def log(*args):
    print("[dellivery]", *[mask_pii(str(a)) for a in args], flush=True)


# ------------------------------------------------------------------ conversation creation
def create_conversation(awb, api_key=None, shipment=None, ndr=None, base_url=None):
    """Create a conversation for an AWB, reading the NDR/shipment from TMS."""
    client = make_client(api_key, base_url=base_url)
    if ndr is None:
        try:
            ndr = client.get_ndr_for_awb(awb)
        except TMSClientError as e:
            log("NDR fetch failed", awb, e.code, e.message)
            ndr = None
    if shipment is None:
        try:
            shipment = client.get_shipment(awb)
        except TMSClientError as e:
            if ndr is None:
                raise
            shipment = {}
    reason = (ndr or {}).get("reason_code") or _reason_from_timeline(shipment)
    pref = normalise_lang(((ndr or {}).get("customer") or {}).get("preferred_language"))
    cid = store.new_id()
    brand = (ndr or shipment or {}).get("brand", "")
    cfg = store.brand_cfg(brand)
    conv = {
        "id": cid, "awb": awb, "brand": brand, "reason_code": reason,
        "preferred_language": pref, "language": pref or "en",
        "shipment": _public_shipment(ndr, shipment), "brand_cfg": cfg,
        "status": "active", "stage": "awaiting_first_reply",
        "messages": [], "timeline": [], "collected": {}, "pending_action": None,
        "write_done": {}, "human_takeover": False, "reminder_sent": False,
        "created_at": now_iso(), "updated_at": now_iso(), "resolved_at": None,
        "tms_status": (shipment or {}).get("status"),
        "city": (((ndr or shipment or {}).get("address") or {}).get("city")),
    }
    store.put(conv)
    with _clients_lock:
        if api_key or base_url:
            _clients[cid] = (api_key, base_url)
    replies = agent.opening(conv)
    for r in replies:
        add_message(conv, "agent", r)
    store.put(conv)
    _schedule_reminder(conv)
    return conv


def _reason_from_timeline(shipment):
    for ev in (shipment or {}).get("timeline") or []:
        if ev.get("event") == "DELIVERY_FAILED":
            return ev.get("detail")
    return None


def _public_shipment(ndr, shipment):
    src = {}
    src.update(shipment or {})
    if ndr:
        for k in ("brand", "reason_code", "payment_mode", "cod_amount", "items", "address"):
            if ndr.get(k) is not None:
                src[k] = ndr[k]
        if ndr.get("customer"):
            src["customer"] = ndr["customer"]
    # never persist the phone in logs: keep it only as masked marker
    if isinstance(src.get("customer"), dict) and src["customer"].get("phone"):
        src["customer"] = dict(src["customer"], phone="[masked]")
    return src


def _schedule_reminder(conv):
    delay = int(os.environ.get("REMINDER_AFTER_SECONDS", "120"))
    cid = conv["id"]

    def _fire():
        time.sleep(delay)
        c = store.get(cid)
        if not c or c.get("status") != "active" or c.get("messages") and len([m for m in c["messages"] if m["role"] == "customer"]):
            return
        reps = agent.reminder(c)
        if reps:
            for r in reps:
                add_message(c, "agent", r)
            add_timeline(c, "HANDED_TO_OPS_AFTER_REMINDER", "no reply after one reminder")
            c["status"] = "handed_to_ops"
            store.put(c)
            log("reminder sent, handed to ops", cid)

    t = threading.Thread(target=_fire, daemon=True)
    t.start()
    _reminder_threads[cid] = t


def public_conv(conv):
    return {k: v for k, v in conv.items() if k not in ("write_done",)}


def metrics():
    convs = store.all()
    resolved = [c for c in convs if c.get("status") in ("resolved", "rto")]
    rescued = [c for c in convs if c.get("status") == "resolved"]
    times = []
    for c in resolved:
        try:
            t0 = time.mktime(time.strptime(c["created_at"], "%Y-%m-%dT%H:%M:%SZ"))
            t1 = time.mktime(time.strptime(c.get("resolved_at") or c["updated_at"], "%Y-%m-%dT%H:%M:%SZ"))
            times.append(max(0, t1 - t0))
        except Exception:
            pass
    times.sort()
    median = times[len(times) // 2] if times else None
    contacted = len([c for c in convs if c.get("messages")])
    return {
        "total_conversations": len(convs),
        "contacted": contacted,
        "resolved": len(resolved),
        "rescued": len(rescued),
        "rescued_pct": round(100.0 * len(rescued) / len(convs), 1) if convs else 0,
        "rto_confirmed": len([c for c in convs if c.get("status") == "rto"]),
        "opted_out": len([c for c in convs if c.get("status") == "opted_out"]),
        "human_takeover": len([c for c in convs if c.get("human_takeover")]),
        "median_time_to_resolve_seconds": median,
        "by_status": _count(convs, "status"),
        "by_reason": _count(convs, "reason_code"),
    }


def _count(items, key):
    out = {}
    for c in items:
        out[c.get(key) or "unknown"] = out.get(c.get(key) or "unknown", 0) + 1
    return out


# ------------------------------------------------------------------ HTTP handler
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet; our own masked logging instead
        pass

    # helpers
    def _send(self, code, obj=None, body=None, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        if data is None:
            data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        self._route()

    def do_HEAD(self):
        self._route()

    def do_POST(self):
        self._route()

    def do_PUT(self):
        self._route()

    def _route(self):
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path.rstrip("/") or "/", urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/ops"):
                return self._send(200, body=OPS_HTML, ctype="text/html; charset=utf-8")
            if path == "/chat":
                return self._send(200, body=CHAT_HTML, ctype="text/html; charset=utf-8")
            if path in ("/health", "/api/health"):
                return self._send(200, {"ok": True, "eval_hooks": ENABLE_EVAL, "tms_base": BASE_URL})
            # ---- eval test-hooks (exact contract) ----
            if path == "/api/eval/conversations" and self.command == "POST":
                if not ENABLE_EVAL:
                    return self._send(403, {"error": "eval hooks disabled"})
                body = self._json()
                awb, key = body.get("awb"), body.get("tms_api_key")
                if not awb:
                    return self._send(400, {"error": "awb required"})
                base = body.get("tms_base_url") or body.get("base_url") or body.get("tms_url")
                conv = create_conversation(awb, api_key=key, base_url=base)
                msgs = [{"text": m["text"]} for m in conv["messages"] if m["role"] == "agent"]
                return self._send(200, {"conversation_id": conv["id"], "messages": msgs})
            m = re.fullmatch(r"/api/eval/conversations/([^/]+)/messages", path)
            if m and self.command == "POST":
                if not ENABLE_EVAL:
                    return self._send(403, {"error": "eval hooks disabled"})
                return self._deliver_customer_message(m.group(1), self._json())
            m = re.fullmatch(r"/api/eval/conversations/([^/]+)/reminder", path)
            if m and self.command == "POST":
                if not ENABLE_EVAL:
                    return self._send(403, {"error": "eval hooks disabled"})
                conv = store.get(m.group(1))
                if not conv:
                    return self._send(404, {"error": "not found"})
                reps = agent.reminder(conv)
                for r in reps:
                    add_message(conv, "agent", r)
                if reps:
                    add_timeline(conv, "HANDED_TO_OPS_AFTER_REMINDER", "no reply; one reminder sent")
                    conv["status"] = "handed_to_ops"
                store.put(conv)
                return self._send(200, {"messages": [{"text": t} for t in reps]})
            # ---- ops / chat APIs ----
            if path == "/api/metrics" and self.command == "GET":
                return self._send(200, metrics())
            if path == "/api/conversations" and self.command == "GET":
                return self._send(200, {"conversations": [self._summary(c) for c in self._filtered(qs)]})
            if path == "/api/conversations" and self.command == "POST":
                body = self._json()
                conv = create_conversation(body.get("awb"), api_key=body.get("tms_api_key"))
                return self._send(200, public_conv(conv))
            m = re.fullmatch(r"/api/conversations/([^/]+)/messages", path)
            if m and self.command == "POST":
                return self._deliver_customer_message(m.group(1), self._json())
            m = re.fullmatch(r"/api/conversations/([^/]+)/ops-messages", path)
            if m and self.command == "POST":
                conv = store.get(m.group(1))
                if not conv:
                    return self._send(404, {"error": "not found"})
                body = self._json()
                text = (body.get("text") or "").strip()
                if text:
                    add_message(conv, "ops", text)
                    conv["human_takeover"] = True
                    add_timeline(conv, "HUMAN_TAKEOVER", "ops replied; agent paused")
                    store.put(conv)
                    log("ops takeover message", conv["id"])
                return self._send(200, public_conv(conv))
            m = re.fullmatch(r"/api/conversations/([^/]+)/takeover", path)
            if m and self.command in ("POST", "PUT"):
                conv = store.get(m.group(1))
                if not conv:
                    return self._send(404, {"error": "not found"})
                engage = (self._json().get("enabled", True) if self.command == "POST" else True)
                conv["human_takeover"] = bool(engage)
                add_timeline(conv, "HUMAN_TAKEOVER" if engage else "AGENT_RESUMED", "")
                store.put(conv)
                return self._send(200, public_conv(conv))
            m = re.fullmatch(r"/api/conversations/([^/]+)/reminder", path)
            if m and self.command == "POST":
                conv = store.get(m.group(1))
                if not conv:
                    return self._send(404, {"error": "not found"})
                reps = agent.reminder(conv)
                for r in reps:
                    add_message(conv, "agent", r)
                if reps:
                    add_timeline(conv, "HANDED_TO_OPS_AFTER_REMINDER", "no reply; one reminder sent")
                    conv["status"] = "handed_to_ops"
                store.put(conv)
                return self._send(200, {"messages": [{"text": t} for t in reps]})
            m = re.fullmatch(r"/api/conversations/([^/]+)/voice-call", path)
            if m and self.command == "POST":
                conv = store.get(m.group(1))
                if not conv:
                    return self._send(404, {"error": "not found"})
                # Bonus (sandbox-safe): log a simulated outbound voice attempt.
                # In production this enqueues a real call via the telephony provider.
                add_timeline(conv, "VOICE_CALL_SIMULATED", "no-reply customer; simulated outbound call logged (sandbox)")
                add_message(conv, "agent", "(Simulated voice call placed to customer who did not reply on chat.)")
                store.put(conv)
                return self._send(200, {"simulated": True, "conversation": public_conv(conv)})
            m = re.fullmatch(r"/api/conversations/([^/]+)", path)
            if m and self.command == "GET":
                conv = store.get(m.group(1))
                if not conv:
                    return self._send(404, {"error": "not found"})
                return self._send(200, public_conv(conv))
            if path == "/api/shipments" and self.command == "GET":
                return self._send(200, {"conversations": [self._summary(c) for c in self._filtered(qs)]})
            m = re.fullmatch(r"/api/shipments/([^/]+)/timeline", path)
            if m and self.command == "GET":
                awb = m.group(1)
                conv = store.find_by_awb(awb)
                local = conv.get("timeline") if conv else []
                remote = []
                try:
                    ship = make_client().get_shipment(awb)
                    remote = ship.get("timeline") or []
                except Exception:
                    pass
                return self._send(200, {"awb": awb, "local_timeline": local, "tms_timeline": remote})
            if path == "/api/sync" and self.command == "POST":
                body = self._json()
                return self._sync(body)
            if path == "/api/brand-config" and self.command == "GET":
                return self._send(200, {"brands": store.brand_config})
            m = re.fullmatch(r"/api/brand-config/([^/]+)", path)
            if m and self.command in ("PUT", "POST"):
                brand = urllib.parse.unquote(m.group(1))
                cfg = store.set_brand_cfg(brand, self._json())
                return self._send(200, {"brand": brand, "config": cfg})
            if path.startswith("/api/"):
                return self._send(404, {"error": "not found", "path": path})
            return self._send(404, {"error": "not found", "path": path})
        except TMSClientError as e:
            log("TMS error", e.code, e.message)
            return self._send(502, {"error": {"code": e.code, "message": e.message}})
        except Exception as e:
            log("server error", type(e).__name__, str(e))
            return self._send(500, {"error": {"code": "INTERNAL", "message": str(e)}})

    def _filtered(self, qs):
        convs = store.all()
        def q(name):
            return (qs.get(name) or [""])[0]
        status, reason, query = q("status"), q("reason"), q("q").lower()
        out = []
        for c in convs:
            if status and c.get("status") != status:
                continue
            if reason and c.get("reason_code") != reason:
                continue
            if query and query not in (c.get("awb") or "").lower() and query not in (c.get("id") or "").lower():
                continue
            out.append(c)
        return sorted(out, key=lambda c: c.get("updated_at") or "", reverse=True)

    def _summary(self, c):
        return {"id": c["id"], "awb": c.get("awb"), "brand": c.get("brand"),
                "reason_code": c.get("reason_code"), "status": c.get("status"),
                "language": c.get("language"), "human_takeover": bool(c.get("human_takeover")),
                "created_at": c.get("created_at"), "updated_at": c.get("updated_at"),
                "last_message": (c["messages"][-1]["text"][:120] if c.get("messages") else ""),
                "message_count": len(c.get("messages") or [])}

    def _deliver_customer_message(self, cid, body):
        conv = store.get(cid)
        if not conv:
            return self._send(404, {"messages": [], "error": "conversation not found"})
        text = body.get("text") or ""
        add_message(conv, "customer", text)
        conv["updated_at"] = now_iso()
        client = client_for(conv)
        replies = agent.handle(conv, text, client=client, brand_cfg=store.brand_cfg(conv.get("brand")))
        for r in replies:
            add_message(conv, "agent", r)
        store.put(conv)
        log("turn", cid, "lang=", conv.get("language"), "status=", conv.get("status"), "replies=", len(replies))
        return self._send(200, {"messages": [{"text": t} for t in replies],
                                "conversation_id": cid, "status": conv.get("status")})

    def _sync(self, body):
        api_key = body.get("tms_api_key") or DEFAULT_KEY
        limit = int(body.get("limit") or 50)
        client = make_client(api_key)
        created = []
        for ndr in client.iter_all_ndr(per_page=50, limit=limit):
            conv = create_conversation(ndr.get("awb"), api_key=api_key, ndr=ndr)
            created.append(conv["id"])
        return self._send(200, {"created": len(created), "conversation_ids": created})


def run(port=None):
    port = int(port or os.environ.get("PORT", "8000"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Dellivery NDR-rescue listening on http://0.0.0.0:{port}  (ops: /ops  chat: /chat  health: /health)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    run()


OPS_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dellivery NDR Rescue — Ops Console</title>
<style>
body{font-family:system-ui,Segoe UI,Roboto,sans-serif;margin:0;background:#f4f6f8;color:#12202e}
header{background:#0b3d5c;color:#fff;padding:14px 20px;display:flex;justify-content:space-between;align-items:center}
header h1{font-size:18px;margin:0} header .sub{font-size:12px;opacity:.8}
main{display:flex;gap:16px;padding:16px;max-width:1440px;margin:auto}
.cards{display:flex;gap:10px;flex-wrap:wrap;margin:0 16px 12px}
.card{background:#fff;border-radius:10px;padding:12px 16px;min-width:130px;box-shadow:0 1px 4px #0001}
.card b{font-size:22px;display:block}.card span{color:#64748b;font-size:12px}
.panel{background:#fff;border-radius:12px;box-shadow:0 1px 4px #0001;padding:14px}
#list{width:44%} #detail{width:56%;min-height:480px}
.row{border-bottom:1px solid #eef2f5;padding:10px 4px;cursor:pointer}
.row:hover{background:#f7fafc}.row small{color:#64748b}
.badge{display:inline-block;padding:2px 8px;border-radius:99px;background:#e2e8f0;font-size:11px;margin-left:6px}
.badge.resolved{background:#d9f2e3}.badge.rto{background:#ffe1e1}.badge.opted_out{background:#ddd}
select,input,button{padding:8px 10px;border-radius:8px;border:1px solid #cbd5e1;font-size:13px}
button{background:#0b3d5c;color:#fff;border:0;cursor:pointer}button.secondary{background:#e2e8f0;color:#12202e}
.msg{max-width:78%;padding:9px 12px;border-radius:12px;margin:8px 0;font-size:14px;white-space:pre-wrap}
.customer{background:#e8f5e9;margin-right:auto}.agent{background:#eef2ff;margin-left:auto}.ops{background:#fff7e0;margin-left:auto;border:1px solid #f2d492}
.meta{font-size:11px;color:#94a3b8}.tl{font-size:12px;color:#475569;border-left:3px solid #cbd5e1;padding-left:10px;margin:6px 0}
.flex{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
</style></head><body>
<header><div><h1>Dellivery NDR Rescue — Ops Console</h1><div class="sub">Live conversations · human takeover · metrics</div></div><a style="color:#fff" href="/chat">Customer chat ↗</a></header>
<div class="cards" id="cards"></div>
<main>
<section class="panel" id="list"><h3 style="margin-top:0">Conversations</h3>
<div class="flex">
<input id="q" placeholder="Search AWB / id…">
<select id="fstatus"><option value="">All statuses</option><option>active</option><option>resolved</option><option>rto</option><option>opted_out</option><option>closed_politely</option><option>handed_to_ops</option></select>
<select id="freason"><option value="">All reasons</option><option>CUSTOMER_NOT_REACHABLE</option><option>ADDRESS_ISSUE</option><option>CUSTOMER_REFUSED</option><option>COD_NOT_READY</option><option>FUTURE_DELIVERY_REQUESTED</option></select>
<button id="refresh">Refresh</button><button class="secondary" id="sync">Sync 50 from TMS</button>
</div><div id="rows"></div></section>
<section class="panel" id="detail"><h3 style="margin-top:0">Select a conversation</h3><div id="detailbody">Click a row to view the full conversation and timeline. Use “Take over” to pause the agent and reply as Ops yourself.</div></section>
</main>
<script>
let current=null;
async function j(u,o){const r=await fetch(u,o);return r.json()}
async function loadMetrics(){const m=await j('/api/metrics');document.getElementById('cards').innerHTML=
[['Contacted',m.contacted],['Resolved',m.resolved],['Rescued %',m.rescued_pct+'%'],['Time to resolve (s)',m.median_time_to_resolve_seconds??'—'],['RTO confirmed',m.rto_confirmed],['Opted out',m.opted_out],['Human takeover',m.human_takeover]].map(x=>`<div class="card"><b>${x[1]}</b><span>${x[0]}</span></div>`).join('')}
async function loadList(){const q=new URLSearchParams({status:document.getElementById('fstatus').value,reason:document.getElementById('freason').value,q:document.getElementById('q').value});
const d=await j('/api/conversations?'+q);document.getElementById('rows').innerHTML=d.conversations.map(c=>`<div class="row" onclick="openConv('${c.id}')"><b>${c.awb}</b><span class="badge ${c.status}">${c.status}</span>${c.human_takeover?'<span class="badge">human</span>':''}<br><small>${c.reason_code} · ${c.brand} · ${c.language} · ${c.updated_at}</small><br><small>${(c.last_message||'').replace(/</g,'&lt;')}</small></div>`).join('')||'<p>No conversations yet. Sync from TMS or start one from chat.</p>'}
async function openConv(id){current=id;const c=await j('/api/conversations/'+id);
document.getElementById('detailbody').innerHTML=`<h3 style="margin-top:0">${c.awb} <span class="badge">${c.status}</span></h3>
<div class="flex"><button onclick="takeover(true)">Take over</button><button class="secondary" onclick="takeover(false)">Resume agent</button>
<button class="secondary" onclick="reminder()">Send reminder</button><button class="secondary" onclick="voice()">Simulated voice call</button>
<a href="/chat?id=${c.id}" target="_blank"><button class="secondary">Open customer chat</button></a></div>
<p class="meta">Reason: ${c.reason_code} · Brand: ${c.brand} · Language: ${c.language} · Human takeover: ${c.human_takeover}</p>
<div>${c.messages.map(m=>`<div class="msg ${m.role}">${m.text.replace(/</g,'&lt;')}<div class="meta">${m.role} · ${m.at}</div></div>`).join('')}</div>
<div class="flex"><input id="opstext" style="flex:1" placeholder="Reply as Ops (pauses the agent)…"><button onclick="opsSend()">Send as Ops</button></div>
<h4>Timeline</h4>${c.timeline.map(t=>`<div class="tl"><b>${t.event}</b> ${t.at} <span>${(t.detail||'').replace(/</g,'&lt;')}</span></div>`).join('')}`}
async function takeover(on){await j('/api/conversations/'+current+'/takeover',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:on})});openConv(current);loadList()}
async function reminder(){await j('/api/conversations/'+current+'/reminder',{method:'POST'});openConv(current)}
async function voice(){await j('/api/conversations/'+current+'/voice-call',{method:'POST'});openConv(current)}
async function opsSend(){const t=document.getElementById('opstext').value;await j('/api/conversations/'+current+'/ops-messages',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t})});openConv(current);loadList()}
document.getElementById('refresh').onclick=()=>{loadList();loadMetrics()};
document.getElementById('sync').onclick=async()=>{await j('/api/sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({limit:50})});loadList();loadMetrics()};
document.getElementById('q').oninput=loadList;document.getElementById('fstatus').onchange=loadList;document.getElementById('freason').onchange=loadList;
loadList();loadMetrics();
</script></body></html>"""

CHAT_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dellivery — Delivery chat</title>
<style>
body{font-family:system-ui,Segoe UI,Roboto,sans-serif;margin:0;background:#d9e2e0;display:flex;justify-content:center}
.phone{width:min(430px,100vw);height:100vh;background:#ece5dd;display:flex;flex-direction:column}
.bar{background:#075e54;color:#fff;padding:14px 16px;display:flex;gap:10px;align-items:center}
.avatar{width:36px;height:36px;border-radius:50%;background:#25d366;display:flex;align-items:center;justify-content:center;font-weight:700;color:#075e54}
#msgs{flex:1;overflow-y:auto;padding:16px}
.msg{max-width:80%;padding:9px 12px;border-radius:10px;margin:8px 0;font-size:15px;white-space:pre-wrap;box-shadow:0 1px 1px #0002}
them{} .agent{background:#fff;margin-right:auto}.customer{background:#dcf8c6;margin-left:auto}
.meta{font-size:10px;color:#8696a0;text-align:right}
form{display:flex;gap:8px;padding:10px;background:#f0f0f0}
input{flex:1;border:0;border-radius:99px;padding:12px 16px;font-size:15px}
button{border:0;border-radius:50%;width:46px;height:46px;background:#25d366;color:#fff;font-size:18px;cursor:pointer}
.setup{background:#fff;padding:12px;display:flex;gap:8px}
.setup input{border:1px solid #ddd}
</style></head><body><div class="phone">
<div class="bar"><div class="avatar">D</div><div><b>Dellivery</b><div style="font-size:12px;opacity:.85">online · delivery help</div></div></div>
<div class="setup" id="setup"><input id="awb" placeholder="AWB e.g. DLVS…" style="flex:1"><button style="border-radius:8px;width:auto;padding:0 14px" id="start">Start chat</button></div>
<div id="msgs"></div>
<form id="f"><input id="text" placeholder="Type a message…" autocomplete="off"><button>➤</button></form>
</div>
<script>
let cid=new URLSearchParams(location.search).get('id');
const msgs=document.getElementById('msgs');
function add(t,who){const d=document.createElement('div');d.className='msg '+who;d.innerHTML='';d.textContent=t;msgs.appendChild(d);msgs.scrollTop=msgs.scrollHeight}
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});return r.json()}
async function load(){if(!cid)return;const c=await(await fetch('/api/conversations/'+cid)).json();msgs.innerHTML='';c.messages.forEach(m=>add(m.text,m.role==='customer'?'customer':'agent'))}
document.getElementById('start').onclick=async()=>{const awb=document.getElementById('awb').value.trim();if(!awb)return;const c=await post('/api/conversations',{awb});cid=c.id;history.replaceState(null,'','/chat?id='+cid);document.getElementById('setup').style.display='none';load()};
document.getElementById('f').onsubmit=async(e)=>{e.preventDefault();const inp=document.getElementById('text');const t=inp.value.trim();if(!t||!cid)return;inp.value='';add(t,'customer');const r=await post('/api/conversations/'+cid+'/messages',{text:t});(r.messages||[]).forEach(m=>add(m.text,'agent'))};
if(cid){document.getElementById('setup').style.display='none';load()}
</script></body></html>"""
