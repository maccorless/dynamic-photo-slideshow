"""Optional phone/web remote control for the slideshow (REMOTE_CONTROL_* settings).

Off by default. When enabled it serves a tiny control page and a JSON API on the local network:

    GET  /?t=<token>            control page (mobile friendly)
    GET  /api/status            what is showing, paused/asleep, library + health numbers
    POST /api/command {"cmd"}   next | back | toggle_pause | pause | resume | block | unblock |
                                sleep | wake

Security model (read before enabling):
  * Every request needs the secret token (header X-Token or ?t=), compared in constant time.
    The token is generated once and stored 0600 in the cache dir; the full URL is written to a
    0600 file. The token is never written to the log.
  * Only the fixed command list above is accepted; request bodies are capped at 1 KB.
  * Traffic is plain HTTP. Anyone who can sniff your Wi-Fi can read the token, so use it only on
    a network you trust, or set REMOTE_CONTROL_BIND to 127.0.0.1 (e.g. behind an SSH tunnel).
  * Commands are only queued here; the slideshow executes them on its main thread.
"""
import hmac
import json
import logging
import os
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, Optional
from urllib.parse import parse_qs, urlparse

ALLOWED_COMMANDS = ("next", "back", "toggle_pause", "pause", "resume", "block", "unblock", "sleep", "wake")
MAX_BODY = 1024

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Photo Frame</title><style>
body{font-family:-apple-system,system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:16px;max-width:480px;margin:auto}
h1{font-size:18px;margin:0 0 4px}#now{color:#9ab;font-size:14px;min-height:40px;margin-bottom:12px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
button{font-size:18px;padding:18px 8px;border:0;border-radius:12px;background:#2d6cdf;color:#fff}
button.warn{background:#b3402a}button.alt{background:#3a3f47}button:active{opacity:.6}
#msg{margin-top:12px;color:#8c8;min-height:20px;font-size:14px}small{color:#789}
</style></head><body>
<h1>Photo Frame</h1><div id="now">loading...</div>
<div class="grid">
<button onclick="c('back')">&#9664; Back</button><button onclick="c('next')">Next &#9654;</button>
<button class="alt" onclick="c('toggle_pause')">Pause / Play</button>
<button class="warn" onclick="if(confirm('Never show this photo again?'))c('block')">Never show</button>
<button class="alt" onclick="c('unblock')">Undo never-show</button>
<button class="alt" onclick="c('sleep')">Sleep screen</button>
<button class="alt" onclick="c('wake')">Wake screen</button>
</div><div id="msg"></div><p><small id="stat"></small></p>
<script>
const T=new URLSearchParams(location.search).get('t')||'';
async function api(path,opt){opt=opt||{};opt.headers=Object.assign({'X-Token':T},opt.headers||{});
 const r=await fetch(path,opt);if(!r.ok)throw new Error(r.status===401?'bad token':'error '+r.status);return r.json();}
async function c(cmd){try{const j=await api('/api/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cmd})});
 document.getElementById('msg').textContent=j.ok?'sent: '+cmd:'rejected';setTimeout(s,700);}catch(e){document.getElementById('msg').textContent=e.message;}}
async function s(){try{const j=await api('/api/status');
 document.getElementById('now').textContent=(j.asleep?'(sleeping) ':'')+(j.paused?'(paused) ':'')+(j.current&&j.current.filename||'-')+(j.current&&j.current.date?'  '+j.current.date.slice(0,10):'');
 document.getElementById('stat').textContent=j.photo_count+' photos, '+j.blocked_count+' hidden, '+j.slides_shown+' shown, up '+Math.round(j.uptime_seconds/60)+' min';}
 catch(e){document.getElementById('now').textContent=e.message;}}
s();setInterval(s,5000);
</script></body></html>"""


def load_or_create_token(path: Path) -> str:
    """Return the persistent token, creating it (mode 0600) on first use."""
    path = Path(path)
    try:
        token = path.read_text().strip()
        if len(token) >= 16:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    os.chmod(path, 0o600)
    return token


def lan_ip() -> str:
    """Best-effort LAN address for the URL file (no traffic is actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class RemoteServer:
    def __init__(self, submit: Callable[[str], bool], status: Callable[[], Dict],
                 token: str, host: str = "0.0.0.0", port: int = 8765):
        self.submit, self.status, self.token = submit, status, token
        self.host, self.port = host, port
        self.logger = logging.getLogger(__name__)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.bound_port: Optional[int] = None

    def start(self) -> bool:
        server = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 5                      # drop slow/stalled clients

            def log_message(self, fmt, *args):   # never log request lines (they can carry the token)
                server.logger.debug("remote: %s", fmt % args if args else fmt)

            def _authorized(self) -> bool:
                supplied = self.headers.get("X-Token") or parse_qs(urlparse(self.path).query).get("t", [""])[0]
                return hmac.compare_digest(supplied.encode(), server.token.encode())

            def _send(self, code, body: bytes, ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code, obj):
                self._send(code, json.dumps(obj, default=str).encode())

            def do_GET(self):
                path = urlparse(self.path).path
                if path == "/" or path == "/index.html":
                    # The page itself is public HTML with no data; the API calls need the token.
                    return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
                if not self._authorized():
                    return self._json(401, {"error": "unauthorized"})
                if path == "/api/status":
                    return self._json(200, server.status())
                if path == "/api/health":
                    return self._json(200, {"ok": True, "status": server.status()})
                self._json(404, {"error": "not found"})

            def do_POST(self):
                if not self._authorized():
                    return self._json(401, {"error": "unauthorized"})
                if urlparse(self.path).path != "/api/command":
                    return self._json(404, {"error": "not found"})
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > MAX_BODY:
                        return self._json(413, {"error": "bad body size"})
                    cmd = json.loads(self.rfile.read(length)).get("cmd")
                except (ValueError, AttributeError):
                    return self._json(400, {"error": "bad request"})
                if cmd not in ALLOWED_COMMANDS:
                    return self._json(400, {"ok": False, "error": "unknown command"})
                self._json(200, {"ok": bool(server.submit(cmd)), "cmd": cmd})

        try:
            self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        except OSError as e:
            self.logger.error(f"Remote control could not listen on {self.host}:{self.port}: {e}")
            return False
        self._httpd.daemon_threads = True
        self.bound_port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=lambda: self._httpd.serve_forever(poll_interval=0.05), name="remote-control", daemon=True)
        self._thread.start()
        self.logger.info(f"Remote control listening on {self.host}:{self.bound_port}")
        return True

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
