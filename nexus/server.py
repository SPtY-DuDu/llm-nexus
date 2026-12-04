"""HTTP server for LLM Nexus — built on http.server with threading.

Routes:
  POST /v1/chat/completions   OpenAI chat
  POST /v1/messages           Anthropic messages
  GET  /v1/models             model list (auto-translated)
  GET  /healthz               health check
  GET  /status                JSON status / metrics / pool
  GET  /dashboard             live web dashboard
  GET  /dashboard/data        dashboard data JSON
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import os

from . import __version__
from .config import Config
from .gateway import Gateway, GatewayResult

LOG = logging.getLogger("nexus.server")

_WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# Static assets served under /app/
_STATIC = {
    "/app/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/app/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
    "/app/icon-192.png": ("icon-192.png", "image/png"),
    "/app/icon-512.png": ("icon-512.png", "image/png"),
    "/app/index.html": ("index.html", "text/html; charset=utf-8"),
}

# Mobile-first PWA dashboard (loaded from disk; falls back to inline stub).
def _load_dashboard() -> bytes:
    path = os.path.join(_WEB_DIR, "index.html")
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return DASHBOARD_HTML.encode("utf-8")


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LLM Nexus · Live Dashboard</title>
<style>
:root{--bg:#0a0e17;--card:#121826;--line:#1f2937;--txt:#e5e7eb;--mut:#94a3b8;
--acc:#38bdf8;--ok:#34d399;--bad:#f87171;--warn:#fbbf24;--violet:#a78bfa}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,monospace}
header{padding:20px 28px;border-bottom:1px solid var(--line);display:flex;
align-items:center;justify-content:space-between}
h1{margin:0;font-size:20px;letter-spacing:.5px}
h1 span{color:var(--acc)}.badge{background:var(--card);border:1px solid var(--line);
padding:4px 10px;border-radius:20px;color:var(--mut);font-size:12px}
.live{color:var(--ok)}.wrap{padding:24px 28px;max-width:1400px;margin:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px}
.card .label{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:1px}
.card .val{font-size:30px;font-weight:700;margin-top:8px}
.card .sub{color:var(--mut);font-size:12px;margin-top:4px}
.sec{margin-top:28px}.sec h2{font-size:15px;color:var(--mut);text-transform:uppercase;
letter-spacing:1px;margin-bottom:12px}
table{width:100%;border-collapse:collapse;background:var(--card);
border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:10px 14px;border-bottom:1px solid var(--line);font-size:13px}
th{color:var(--mut);font-weight:600;background:#0d1320}
tr:last-child td{border-bottom:none}
.pill{padding:2px 8px;border-radius:12px;font-size:11px;font-weight:600}
.p-closed{background:#064e3b;color:#6ee7b7}.p-open{background:#7f1d1d;color:#fca5a5}
.p-half{background:#78350f;color:#fcd34d}
.bar{height:6px;background:#1f2937;border-radius:3px;overflow:hidden;margin-top:6px}
.bar>i{display:block;height:100%;background:var(--acc)}
.ok{color:var(--ok)}.bad{color:var(--bad)}.dim{color:var(--mut)}
footer{padding:20px 28px;color:var(--mut);font-size:12px;border-top:1px solid var(--line)}
</style></head><body>
<header><h1>⚡ LLM <span>NEXUS</span></h1>
<div><span class="badge live">● LIVE</span> <span class="badge" id="ver">v1.0.0</span></div></header>
<div class="wrap">
<div class="grid" id="cards"></div>
<div class="sec"><h2>Upstreams &amp; API Keys</h2><table id="pool">
<thead><tr><th>Upstream</th><th>Proto</th><th>Rotation</th><th>Keys</th><th>Healthy</th><th>Key details</th></tr></thead>
<tbody></tbody></table></div>
<div class="sec"><h2>Recent Requests</h2><table id="recent">
<thead><tr><th>Time</th><th>Proto</th><th>Model</th><th>Upstream</th><th>Key</th><th>Status</th><th>Latency</th></tr></thead>
<tbody></tbody></table></div>
</div>
<footer>LLM Nexus · multi-key rotation · circuit breaking · protocol translation · zero dependencies</footer>
<script>
const $=s=>document.querySelector(s);
function esc(s){return String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
function fmt(n){return n>=1e6?(n/1e6).toFixed(1)+'M':n>=1e3?(n/1e3).toFixed(1)+'k':n}
function cards(d){
 const m=d.metrics;
 const items=[
  ['Requests',fmt(m.requests_total),'uptime '+fmt(m.uptime_seconds)+'s','var(--acc)'],
  ['Error rate',(m.error_rate*100).toFixed(1)+'%',m.errors_total+' errors',m.error_rate>0.05?'var(--bad)':'var(--ok)'],
  ['Latency p95',m.latency_ms.p95+' ms','p50 '+m.latency_ms.p50+' · p99 '+m.latency_ms.p99,'var(--violet)'],
  ['Healthy keys',d.pool.healthy_keys+' / '+d.pool.total_keys,'across '+d.pool.upstreams.length+' upstreams',d.pool.healthy_keys?'var(--ok)':'var(--bad)'],
  ['Tokens in/out',fmt(m.input_tokens)+' / '+fmt(m.output_tokens),'prompt / completion','var(--warn)'],
  ['Rate limit',d.rate_limit.enabled?fmt(d.rate_limit.rate_per_minute)+'/m':'∞',d.rate_limit.enabled?fmt(d.rate_limit.tokens_available)+' tokens left':'unlimited','var(--acc)'],
 ];
 $('#cards').innerHTML=items.map(([l,v,s,c])=>`<div class="card"><div class="label">${l}</div><div class="val" style="color:${c}">${v}</div><div class="sub">${s}</div></div>`).join('');
}
function pool(d){
 const rows=d.pool.upstreams.map(u=>{
  const kd=u.keys.map(k=>{const st=k.state;const cls=st==='closed'?'p-closed':st==='open'?'p-open':'p-half';
   return `<span class="pill ${cls}">${esc(k.hint)}</span> <span class="dim">${k.use_count} calls, ${k.avg_latency_ms}ms${k.cooldown_remaining>0?' ⏳'+k.cooldown_remaining+'s':''}</span>`}).join('<br>');
  return `<tr><td><b>${esc(u.name)}</b><br><span class="dim">${esc(u.base_url)}</span></td>
   <td>${esc(u.protocol)}</td><td>${esc(u.rotation)}</td><td>${u.key_count}</td>
   <td class="${u.healthy_keys?'ok':'bad'}">${u.healthy_keys}/${u.key_count}</td><td>${kd}</td></tr>`}).join('');
 $('#pool tbody').innerHTML=rows||'<tr><td colspan="6" class="dim">No upstreams configured</td></tr>';
}
function recent(d){
 const rows=d.metrics.recent.map(r=>{
  const st=r.status>=500?'bad':r.status>=400?'warn':'ok';
  const t=new Date(r.ts*1000).toLocaleTimeString();
  return `<tr><td class="dim">${t}</td><td>${esc(r.protocol)}</td><td>${esc(r.model)}</td>
   <td>${esc(r.upstream)}</td><td class="dim">${esc(r.key_hint)}</td>
   <td class="${st}">${r.status}</td><td>${r.latency_ms} ms</td></tr>`}).join('');
 $('#recent tbody').innerHTML=rows||'<tr><td colspan="7" class="dim">No requests yet</td></tr>';
}
async function tick(){try{const d=await (await fetch('/dashboard/data')).json();
 cards(d);pool(d);recent(d);$('#ver').textContent='v'+d.version;}catch(e){console.error(e)}
 setTimeout(tick,2000)}
tick();
</script></body></html>"""


class NexusHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: Tuple[str, int], gateway: Gateway):
        self.gateway = gateway
        super().__init__(addr, NexusHandler)


class NexusHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LLM-Nexus/" + __version__

    @property
    def gw(self) -> Gateway:
        return self.server.gateway  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    # ---- helpers -------------------------------------------------------
    def _read_body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0:
            return b""
        if n > self.gw.config.max_request_bytes:
            return b""
        return self.rfile.read(n)

    def _headers_dict(self) -> Dict[str, str]:
        return {k: v for k, v in self.headers.items()}

    def _send(self, result: GatewayResult, close: bool = False) -> None:
        headers = dict(result.headers)
        body = result.body
        if result.is_stream():
            self.send_response(result.status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for chunk in result.stream or []:
                    data = chunk.encode("utf-8")
                    self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
                    self.wfile.flush()
                # Zero-length chunk terminates the chunked body properly.
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                # Client disconnected mid-stream; nothing to send, just close.
                pass
            except Exception as e:
                # Abort the chunked body with a trailing CRLF so downstream
                # parsers see a malformed-but-terminated stream rather than
                # hanging forever on a missing terminator.
                LOG.warning("stream aborted: %s", e)
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    pass
            return
        if not body:
            body = b""
        headers.setdefault("Content-Type", "application/json")
        headers["Content-Length"] = str(len(body))
        self.send_response(result.status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, obj: Any, status: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode()
        self._send(GatewayResult(status=status,
                                 headers={"Content-Type": "application/json"},
                                 body=data))

    # ---- routes --------------------------------------------------------
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/healthz", "/health"):
            snap = self.gw.pool.snapshot()
            healthy = snap["healthy_keys"]
            healthy_state = not snap["exhausted"]
            return self._json({
                "status": "ok" if healthy_state else "degraded",
                "version": __version__,
                "healthy_keys": healthy,
                "total_keys": snap["total_keys"],
                "all_healthy": snap["all_healthy"],
            }, 200 if healthy_state else 503)
        if path == "/status":
            return self._json(self.gw.status())
        if path.rstrip("/") == self.gw.config.dashboard.path.rstrip("/"):
            data = _load_dashboard()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/dashboard/data":
            return self._json(self.gw.status())
        if path == "/doctor":
            # Live health probe of every configured key.
            from .doctor import run_doctor
            try:
                report = run_doctor(self.gw.config, check_quota=False, timeout=12.0)
                return self._json(report.to_dict())
            except Exception as e:
                return self._json({"error": {"message": str(e)}}, 500)
        # PWA static assets
        if path in _STATIC:
            fname, ctype = _STATIC[path]
            fpath = os.path.join(_WEB_DIR, fname)
            try:
                with open(fpath, "rb") as fh:
                    data = fh.read()
            except OSError:
                return self._json({"error": {"message": "asset missing"}}, 404)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return
        return self._json({"error": {"message": "not found"}}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path not in ("/v1/chat/completions", "/v1/messages", "/v1/models"):
            return self._json({"error": {"message": "not found"}}, 404)
        body = self._read_body()
        if len(body) > self.gw.config.max_request_bytes:
            return self._json({"error": {"message": "request too large"}}, 413)
        result = self.gw.handle("POST", path, self._headers_dict(), body)
        self._send(result)

    def do_HEAD(self) -> None:
        self.do_GET()


def serve(config: Config, host: Optional[str] = None, port: Optional[int] = None) -> None:
    gateway = Gateway(config)
    h = host or config.listen_host
    p = port or config.listen_port
    server = NexusHTTPServer((h, p), gateway)
    LOG.info("LLM Nexus %s listening on http://%s:%s", __version__, h, p)
    if config.dashboard.enabled:
        LOG.info("dashboard: http://%s:%s%s", h, p, config.dashboard.path)
        LOG.info("手机安装: 浏览器打开上面的地址 → 菜单 → 添加到主屏幕 (PWA)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("shutting down")
    finally:
        server.server_close()
