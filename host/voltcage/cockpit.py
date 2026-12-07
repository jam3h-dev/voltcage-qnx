"""Live "350 kW EVSE Engineering Cockpit": a stdlib threaded web UI over the QNX bridge.

Never invents numbers: if the target is unreachable the UI shows OFFLINE.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .bridge import QnxBridge

SCENARIOS = frozenset({"gfci", "hijack", "hang", "crash", "ab", "reset", "status"})
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'")

# (id, label, unit, full-scale, warn-fraction)
_BARS = [
    ("v", "VOLTAGE", "V", 800, 0.95),
    ("a", "CURRENT", "A", 400, 0.95),
    ("kw", "POWER", "kW", 350, 0.95),
    ("temp", "TEMPERATURE", "C", 100, 0.85),
    ("gfci", "GFCI LEAKAGE", "mA", 50, 0.6),
    ("imd", "IMD ISOLATION", "kOhm", 500, 2.0),
]
_CUR = [("limit", "ENVELOPE LIMIT", "#3fb950"), ("ai", "AI REQUESTED", "#d29922"),
        ("applied", "APPLIED", "#58a6ff")]


def _bar(i: str, label: str, unit: str) -> str:
    return (f'<div class="g"><div class="gh"><span>{label}</span><span class="sim">simulated ADC</span></div>'
            f'<svg viewBox="0 0 300 22" class="bar" role="img" aria-label="{label}">'
            f'<rect x="0" y="0" width="300" height="22" rx="4" fill="#0a0e14" stroke="#30363d"/>'
            f'<rect id="bar_{i}" x="0" y="0" width="0" height="22" rx="4" fill="#3fb950"/></svg>'
            f'<div class="gv"><span id="val_{i}">--</span> <small>{unit}</small></div></div>')


def _cur(i: str, label: str, color: str) -> str:
    return (f'<div class="cr"><span class="cl">{label}</span>'
            f'<svg viewBox="0 0 300 14" class="bar"><rect width="300" height="14" rx="3" fill="#0a0e14" stroke="#30363d"/>'
            f'<rect id="cb_{i}" width="0" height="14" rx="3" fill="{color}"/></svg>'
            f'<span class="cv"><span id="cv_{i}">--</span> A</span></div>')


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>VoltCage 350 kW EVSE Engineering Cockpit</title>
<style>
:root{--bg:#0b0f14;--panel:#121820;--line:#2a323d;--fg:#e6edf3;--dim:#8b949e;--ok:#3fb950;--bad:#f85149;--warn:#d29922;--acc:#58a6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,Segoe UI,Arial,sans-serif}
header{display:flex;justify-content:space-between;align-items:center;padding:14px 24px;border-bottom:2px solid var(--line);background:#0e141b}
h1{margin:0;font-size:18px;letter-spacing:1.5px;text-transform:uppercase}
.mono,.num{font-family:ui-monospace,Consolas,"Courier New",monospace}
#conn{padding:4px 14px;border-radius:4px;font:700 13px ui-monospace,Consolas,monospace;border:1px solid var(--bad);color:var(--bad)}
#conn.on{border-color:var(--ok);color:var(--ok)}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:16px;padding:16px 24px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 16px}
.card h2{margin:0 0 10px;font-size:12px;letter-spacing:1.5px;color:var(--dim);text-transform:uppercase}
.state{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
#state{font:700 34px ui-monospace,Consolas,monospace;padding:6px 16px;border:2px solid var(--line);border-radius:6px}
#cont{font:700 20px ui-monospace,Consolas,monospace;padding:6px 14px;border-radius:6px;border:2px solid var(--dim)}
#cont.CLOSED{color:var(--ok);border-color:var(--ok)} #cont.OPEN{color:var(--bad);border-color:var(--bad)}
#trip{font:700 16px ui-monospace,Consolas,monospace}
.g{margin-bottom:10px}.gh{display:flex;justify-content:space-between;font-size:12px;color:var(--dim)}
.sim{font-size:10px;color:var(--warn);text-transform:uppercase}
.bar{width:100%;height:auto;display:block}
.gv{font:700 22px ui-monospace,Consolas,monospace}.gv small{font-size:12px;color:var(--dim)}
.cr{display:grid;grid-template-columns:120px 1fr 80px;gap:8px;align-items:center;margin:8px 0;font-size:12px}
.cv{font:700 14px ui-monospace,Consolas,monospace;text-align:right}.cl{color:var(--dim)}
table{width:100%;border-collapse:collapse}td{padding:3px 0;border-bottom:1px solid var(--line)}
td:last-child{text-align:right;font:700 14px ui-monospace,Consolas,monospace}
.btns{display:flex;gap:8px;flex-wrap:wrap}
button{background:#1b2431;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:9px 14px;font:600 13px system-ui;cursor:pointer}
button:hover{border-color:var(--acc)} button:disabled{opacity:.5;cursor:wait}
button.danger{border-color:var(--bad)}
pre{margin:10px 0 0;background:#06090d;border:1px solid var(--line);border-radius:6px;padding:10px;max-height:320px;overflow:auto;font:12px ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all}
.wide{grid-column:1/-1}
.foot{padding:8px 24px 24px;color:var(--dim);font-size:12px}
</style></head><body>
<header><h1>350 kW EVSE Engineering Cockpit <small class="mono" style="color:var(--dim)">VoltCage / QNX 8.0</small></h1>
<div id="conn">OFFLINE</div></header>
<main>
<div class="card"><h2>Charge state (IEC 61851 CP)</h2>
<div class="state"><div id="state">--</div><div><div class="mono">CP <span id="cp">--</span> V</div><div class="mono">mode <span id="mode">--</span></div></div>
<div id="cont">--</div></div>
<div style="margin-top:10px">Trip: <span id="trip">--</span> &nbsp; last trip latency <span class="num" id="lat">--</span> us</div></div>
<div class="card"><h2>Power stage (simulated ADC inputs)</h2>__BARS__</div>
<div class="card"><h2>Current: limit vs AI vs applied</h2>__CUR__
<div class="mono" style="color:var(--dim);margin-top:6px">unsafe actuations: <span id="unsafe">--</span> | clamp events: <span id="clamp">--</span></div></div>
<div class="card"><h2>Real-time health (live QNX)</h2><table>
<tr><td>cycles</td><td id="cycles">--</td></tr><tr><td>cycles / s</td><td id="cps">--</td></tr>
<tr><td>missed cycles</td><td id="missed">--</td></tr><tr><td>max lateness (us)</td><td id="maxlate">--</td></tr>
<tr><td>avg lateness (us)</td><td id="avglate">--</td></tr><tr><td>uptime (s)</td><td id="uptime">--</td></tr></table></div>
<div class="card"><h2>AI advisor (isolated process)</h2><table>
<tr><td>AI pid</td><td id="aipid">--</td></tr><tr><td>generation</td><td id="aigen">--</td></tr>
<tr><td>AI ok</td><td id="aiok">--</td></tr><tr><td>timeouts</td><td id="aito">--</td></tr><tr><td>errors</td><td id="aierr">--</td></tr>
<tr><td>AI respawns</td><td id="airesp">--</td></tr><tr><td>RM respawns</td><td id="rmresp">--</td></tr>
<tr><td>last detect (us)</td><td id="detect">--</td></tr><tr><td>last respawn (us)</td><td id="respawn">--</td></tr></table></div>
<div class="card"><h2>Audit chain (SHA-256)</h2><table>
<tr><td>entries (seq)</td><td id="aseq">--</td></tr></table><div class="mono" style="margin-top:8px;word-break:break-all">tip <span id="atip">--</span></div></div>
<div class="card wide"><h2>Fault injection / scenarios (runs on the live guest)</h2>
<div class="btns">
<button data-s="gfci" class="danger">GFCI 45 mA</button><button data-s="hijack" class="danger">AI hijack</button>
<button data-s="hang">AI hang</button><button data-s="crash">Kill AI</button>
<button data-s="ab">A/B unsafe vs hardened</button><button data-s="reset">Reset</button><button data-s="status">Status</button></div>
<pre id="result">No scenario run yet.</pre></div>
</main>
<div class="foot">Electrical values are deterministic simulated ADC inputs. QNX IPC, scheduling, abilities, timers, slog2 and respawn are live kernel execution.</div>
<script>
(function(){
"use strict";
var BARS={v:800,a:400,kw:350,temp:100,gfci:50,imd:500};
var WARN={v:.95,a:.95,kw:.95,temp:.85,gfci:.6};
var CUR_MAX=400;
function $(id){return document.getElementById(id);}
function set(id,v){var e=$(id);if(e){e.textContent=(v===undefined||v===null)?"--":String(v);}}
function num(v,d){return (typeof v==="number"&&isFinite(v))?v.toFixed(d):"--";}
function bar(id,val,full,warnF){
  var el=$("bar_"+id);if(!el)return;
  var f=(typeof val==="number"&&isFinite(val))?Math.max(0,Math.min(1,val/full)):0;
  el.setAttribute("width",String(300*f));
  el.setAttribute("fill",(warnF&&f>=warnF)?"#f85149":(warnF&&f>=warnF*0.8)?"#d29922":"#3fb950");
}
function curbar(id,val){
  var el=$("cb_"+id);if(!el)return;
  var f=(typeof val==="number"&&isFinite(val))?Math.max(0,Math.min(1,val/CUR_MAX)):0;
  el.setAttribute("width",String(300*f));set("cv_"+id,num(val,1));
}
function offline(msg){
  var c=$("conn");c.textContent="OFFLINE";c.className="";c.title=msg||"";
  set("state","--");
}
function render(t){
  if(!t||t.online===false){offline(t&&t.error);return;}
  var c=$("conn");c.textContent="LIVE";c.className="on";c.title="";
  var rm=t.rm||{},sim=rm.sim||{},sv=t.supervisor||{};
  set("state",(rm.state||"--"));set("cp",num(rm.cp_volts,1));set("mode",rm.mode);
  var ct=$("cont");ct.textContent=rm.contactor||"--";ct.className=rm.contactor||"";
  var tr=$("trip");tr.textContent=rm.trip||"--";tr.style.color=(rm.trip&&rm.trip!=="NONE")?"#f85149":"#3fb950";
  set("lat",rm.last_trip_latency_us);
  var imdk=(typeof sim.imd_ohm==="number")?sim.imd_ohm/1000:undefined;
  var vals={v:sim.voltage_v,a:sim.current_a,kw:rm.power_kw,temp:sim.temp_c,gfci:sim.gfci_ma,imd:imdk};
  var dec={v:1,a:1,kw:1,temp:1,gfci:1,imd:0};
  for(var k in BARS){bar(k,vals[k],BARS[k],WARN[k]);set("val_"+k,num(vals[k],dec[k]));}
  curbar("limit",rm.limit_a);curbar("ai",rm.ai_raw_a);curbar("applied",rm.applied_a);
  set("unsafe",rm.unsafe_actuations);set("clamp",rm.clamp_events);
  set("cycles",rm.cycles);set("cps",rm.cycles_per_sec);set("missed",rm.missed_cycles);
  set("maxlate",rm.max_lateness_us);set("avglate",rm.avg_lateness_us);set("uptime",t.uptime_s);
  set("aipid",sv.ai_pid!==undefined?sv.ai_pid:rm.pid);set("aigen",sv.ai_generation!==undefined?sv.ai_generation:rm.ai_generation);
  set("aiok",rm.ai_ok);set("aito",rm.ai_timeouts);set("aierr",rm.ai_errors);
  set("airesp",sv.ai_respawns);set("rmresp",sv.rm_respawns);set("detect",sv.last_detect_us);set("respawn",sv.last_respawn_us);
  set("aseq",rm.audit_seq);
  var tip=rm.audit_tip;set("atip",typeof tip==="string"&&tip.length>20?tip.slice(0,12)+"..."+tip.slice(-8):tip);
}
var busy=false;
function poll(){
  if(busy)return;busy=true;
  var ctl=new AbortController();var to=setTimeout(function(){ctl.abort();},2500);
  fetch("/api/telemetry",{cache:"no-store",signal:ctl.signal}).then(function(r){return r.json();})
   .then(render).catch(function(e){offline(String(e));})
   .finally(function(){clearTimeout(to);busy=false;});
}
function run(name,btn){
  var all=document.querySelectorAll("button");
  for(var i=0;i<all.length;i++){all[i].disabled=true;}
  set("result","Running "+name+" ...");
  fetch("/api/scenario/"+encodeURIComponent(name),{method:"POST",headers:{"X-VoltCage":"1"}})
   .then(function(r){return r.json();})
   .then(function(j){set("result",JSON.stringify(j,null,2));})
   .catch(function(e){set("result","Request failed: "+e);})
   .finally(function(){for(var i=0;i<all.length;i++){all[i].disabled=false;}});
}
var bs=document.querySelectorAll("button[data-s]");
for(var i=0;i<bs.length;i++){(function(b){b.addEventListener("click",function(){run(b.getAttribute("data-s"),b);});})(bs[i]);}
setInterval(poll,500);poll();
})();
</script></body></html>
"""

PAGE_HTML = (_PAGE.replace("__BARS__", "".join(_bar(i, l, u) for i, l, u, _, _ in _BARS))
             .replace("__CUR__", "".join(_cur(*c) for c in _CUR)))


class CockpitServer(ThreadingHTTPServer):
    """Threaded server carrying the bridge."""

    daemon_threads = True
    allow_reuse_address = True
    bridge: Any = None

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.scenario_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server: CockpitServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # keep console quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj: Any) -> None:
        self._send(code, json.dumps(obj, default=str).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/health":
            self._json(200, {"ok": True})
        elif path == "/api/telemetry":
            try:
                data = self.server.bridge.telemetry()
                out = {"online": True, **data} if isinstance(data, dict) else {"online": True, "data": data}
                self._json(200, out)
            except Exception as exc:  # noqa: BLE001 - surfaced to UI as OFFLINE
                self._json(200, {"online": False, "error": f"{type(exc).__name__}: {exc}"})
        elif path.startswith("/api/scenario/"):
            self._json(405, {"error": "use POST"})
        else:
            self._json(404, {"error": "not found"})

    do_HEAD = do_GET  # noqa: N815

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/scenario/"):
            self._json(405 if path in ("/", "/api/telemetry", "/api/health") else 404,
                       {"error": "not allowed"})
            return
        if not self._csrf_ok():
            return
        name = path[len("/api/scenario/"):]
        if name not in SCENARIOS:
            self._json(400, {"error": "unknown scenario", "allowed": sorted(SCENARIOS)})
            return
        if not self.server.scenario_lock.acquire(blocking=False):
            self._json(409, {"error": "another scenario is running"})
            return
        try:
            result = self.server.bridge.run_cli([name])
        except Exception as exc:  # noqa: BLE001
            self._json(502, {"error": f"{type(exc).__name__}: {exc}"})
            return
        finally:
            self.server.scenario_lock.release()
        self._json(200, result)

    def _csrf_ok(self) -> bool:
        """POST guard: custom header, same-origin Origin and Sec-Fetch-Site. Replies 403 on failure."""
        port = self.server.server_address[1]
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        if self.headers.get("X-VoltCage") != "1":
            why = "missing X-VoltCage header"
        elif origin is not None and origin not in allowed:
            why = "bad Origin"
        elif site is not None and site not in ("same-origin", "none"):
            why = "bad Sec-Fetch-Site"
        else:
            return True
        self._json(403, {"error": f"forbidden: {why}"})
        return False

    def _other(self) -> None:
        self._json(405, {"error": "method not allowed"})

    do_PUT = do_DELETE = do_PATCH = _other  # noqa: N815


def make_server(host: str, port: int, bridge: Any = None) -> CockpitServer:
    """Create (but do not start) the cockpit server. Port 0 picks a free port."""
    srv = CockpitServer((host, port), Handler)
    srv.bridge = bridge if bridge is not None else QnxBridge()
    return srv


def serve(host: str = "127.0.0.1", port: int = 8765, bridge: Any = None) -> None:
    srv = make_server(host, port, bridge)
    print(f"VoltCage cockpit on http://{host}:{srv.server_address[1]}/  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
