"""Etiketten-Studio: lokale Weboberfläche mit Live-Vorschau und Druckknopf.

Start:  python -m ptouch_connector.studio [--home ORDNER] [--port 8765] [--no-browser]

Der Webserver läuft in einem Hintergrund-Thread, alle Druckerzugriffe laufen
nacheinander im Haupt-Thread (dort arbeitet das macOS-Bluetooth-Framework zuverlässig).
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import queue
import re
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import Future
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import os
import secrets
import socket
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import layout, protocol, render
from .transport import open_printer

STATIC = Path(__file__).parent / "static"
DEFAULT_TRANSPORT = "bt" if sys.platform == "darwin" else "serial"


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


class Studio:
    def __init__(self, home: Path):
        self.home = home
        self.templates = home / "vorlagen"
        self.jobs: queue.Queue = queue.Queue()
        self.status: dict = {"known": False}
        self.busy = False
        self.stop = threading.Event()
        t = home / ".transport"
        self.transport = t.read_text().strip() if t.exists() else DEFAULT_TRANSPORT
        self.history = home / "verlauf"
        self.settings_file = home / ".einstellungen.json"
        self.settings = {"mirror": False, "length_offset_mm": 0.0, "default_font": None}
        try:
            self.settings.update(json.loads(self.settings_file.read_text()))
        except Exception:  # noqa: BLE001
            pass
        if self.settings.get("default_font") is None or not self.settings.get("font_v2"):
            # Standard: SRHHead(line) Regular, falls installiert (früher automatisch die fette Variante)
            self.settings["default_font"] = pick_default_font(list(layout.list_fonts()))
            self.settings["font_v2"] = True
            try:
                self.settings_file.write_text(json.dumps(self.settings, indent=1))
            except OSError:
                pass
        # ".flip" glich einen inzwischen behobenen Spiegelfehler aus -> entfernen
        legacy = home / ".flip"
        if legacy.exists():
            legacy.unlink()
            log("Alte Einstellung „.flip“ entfernt (Ausrichtung ist jetzt im Programm korrigiert).")

    # --- Netzwerk-Freigabe (iPad & andere Geräte) --------------------------------

    def lan_setup(self, port: int, handler_cls) -> None:
        self.port = port
        self.handler_cls = handler_cls
        self.server = None
        self.caffeinate = None
        self.login_fail: dict = {}
        if not self.settings.get("lan_pin"):
            self.settings["lan_pin"] = f"{secrets.randbelow(10 ** 6):06d}"
            self.settings["lan_salt"] = secrets.token_hex(8)
            self._write_settings()

    def _write_settings(self) -> None:
        try:
            self.settings_file.write_text(json.dumps(self.settings, indent=1))
        except OSError:
            pass

    @property
    def lan_enabled(self) -> bool:
        return bool(self.settings.get("lan"))

    def lan_token(self) -> str:
        raw = f"{self.settings.get('lan_pin')}:{self.settings.get('lan_salt', '')}".encode()
        return hashlib.sha256(raw).hexdigest()

    def bind(self) -> None:
        """Server (neu) starten: lokal nur 127.0.0.1, mit Freigabe auf allen Netzwerk-Adressen."""
        host = "0.0.0.0" if self.lan_enabled else "127.0.0.1"
        old = self.server
        if old is not None:
            old.shutdown()
            old.server_close()
        try:
            self.server = ThreadingHTTPServer((host, self.port), self.handler_cls)
        except OSError as e:
            log(f"Netzwerk-Freigabe nicht möglich ({e}) – nur lokal.")
            self.settings["lan"] = False
            self.server = ThreadingHTTPServer(("127.0.0.1", self.port), self.handler_cls)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self._keep_awake(self.lan_enabled)
        if self.lan_enabled:
            log("Im Netzwerk freigegeben: " + "  ".join(self.lan_urls()))

    def _keep_awake(self, on: bool) -> None:
        # macOS: solange freigegeben, nicht in den Ruhezustand gehen (Bildschirm darf aus)
        if on and self.caffeinate is None and sys.platform == "darwin":
            try:
                self.caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            except OSError:
                self.caffeinate = None
        elif not on and self.caffeinate is not None:
            self.caffeinate.terminate()
            self.caffeinate = None

    def lan_urls(self) -> list:
        urls = []
        name = None
        if sys.platform == "darwin":
            try:
                name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True,
                                      text=True, timeout=3).stdout.strip()
            except Exception:  # noqa: BLE001
                name = None
        name = name or socket.gethostname().split(".")[0]
        if name:
            urls.append(f"http://{name}.local:{self.port}/")
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 9))  # sendet nichts, ermittelt nur die eigene Adresse
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127."):
                urls.append(f"http://{ip}:{self.port}/")
        except OSError:
            pass
        return urls

    def lan_info(self, local: bool) -> dict:
        info = {"enabled": self.lan_enabled, "client_local": local}
        if local:
            urls = self.lan_urls()
            info.update({"urls": urls, "pin": self.settings.get("lan_pin")})
            if urls:
                import qrcode
                qr = qrcode.QRCode(border=2, box_size=6)
                qr.add_data(urls[-1] if len(urls) > 1 else urls[0])
                qr.make(fit=True)
                buf = io.BytesIO()
                qr.make_image(fill_color="#1C2B33", back_color="white").save(buf, "PNG")
                info["qr"] = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        return info

    def set_lan(self, enabled, new_pin: bool = False) -> None:
        if new_pin:
            self.settings["lan_pin"] = f"{secrets.randbelow(10 ** 6):06d}"
            self.settings["lan_salt"] = secrets.token_hex(8)  # alte Anmeldungen werden ungültig
        if enabled is not None:
            changed = bool(enabled) != self.lan_enabled
            self.settings["lan"] = bool(enabled)
            self._write_settings()
            if changed:
                # nach der Antwort neu binden
                threading.Timer(0.3, self.bind).start()
        else:
            self._write_settings()

    def save_settings(self, data: dict) -> dict:
        if "mirror" in data:
            self.settings["mirror"] = bool(data["mirror"])
        if "default_font" in data:
            self.settings["default_font"] = str(data["default_font"] or "")
        for key in ("element_defaults", "quick_defaults"):
            # eigene Standards: {Typ/Schnellstart: {...}}; None entfernt einen Eintrag
            if isinstance(data.get(key), dict):
                cur = dict(self.settings.get(key) or {})
                for k, v in data[key].items():
                    if v is None:
                        cur.pop(str(k), None)
                    elif isinstance(v, dict):
                        cur[str(k)] = v
                self.settings[key] = cur
        if "length_offset_mm" in data:
            self.settings["length_offset_mm"] = max(-50.0, min(50.0, float(data["length_offset_mm"] or 0)))
        self.settings_file.write_text(json.dumps(self.settings, indent=1))
        return self.settings

    def _prep(self, spec: dict) -> dict:
        """Geräte-Einstellungen in die Etikettbeschreibung übernehmen."""
        spec = dict(spec)
        spec["_length_offset_mm"] = float(self.settings.get("length_offset_mm", 0) or 0)
        default = self.settings.get("default_font") or ""
        if default:
            def fill(items):
                return [dict(it, font=it.get("font") or default) if it.get("type") in ("text", "number", "barcode", "qr") else it
                        for it in (items or [])]
            spec["items"] = fill(spec.get("items"))
            series = dict(spec.get("series") or {})
            if isinstance(series.get("rows"), list):
                series["rows"] = [dict(r, items=fill(r["items"])) if isinstance(r, dict) and r.get("items") else r
                                  for r in series["rows"]]
            spec["series"] = series
        return spec

    # --- Drucker-Thread (Haupt-Thread) ------------------------------------------

    def submit(self, fn, timeout: float = 180.0):
        fut: Future = Future()
        self.jobs.put((fn, fut))
        return fut.result(timeout=timeout)

    def run_worker(self) -> None:
        while not self.stop.is_set():
            try:
                fn, fut = self.jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            self.busy = True
            try:
                fut.set_result(fn())
            except Exception as e:  # noqa: BLE001
                log(f"FEHLER: {type(e).__name__}: {e}")
                fut.set_exception(e)
            finally:
                self.busy = False

    def _status_dict(self, st: protocol.Status) -> dict:
        return {
            "known": True,
            "ok": st.ok,
            "errors": st.errors,
            "tape_mm": st.media_width_mm,
            "media": st.media_type,
            "media_code": st.media_type_code,
            "tape_color": st.tape_color[0],
            "tape_css": st.tape_color[1],
            "text_color": st.text_color[0],
            "text_css": st.text_color[1],
            "time": time.strftime("%H:%M:%S"),
        }

    def do_status(self) -> dict:
        log(f"Statusabfrage ({self.transport}) …")
        try:
            with open_printer(self.transport, log=lambda m: None) as p:
                st = p.status()
            self.status = self._status_dict(st)
            log(f"Drucker: {st.media_width_mm} mm, {st.tape_color[0]}, Fehler: {st.errors or 'keine'}")
        except Exception as e:  # noqa: BLE001
            self.status = {"known": False, "error": f"{e}", "time": time.strftime("%H:%M:%S")}
            log(f"Drucker nicht erreichbar: {e}")
        return self.status

    def do_print(self, spec: dict) -> dict:
        original = spec
        spec = self._prep(spec)
        messages: list[str] = []
        with open_printer(self.transport, log=lambda m: None) as p:
            st = p.status()
            self.status = self._status_dict(st)
            if not st.ok:
                raise RuntimeError("Drucker meldet: " + ", ".join(st.errors or [st.status_type]))
            loaded = st.media_width_mm
            tape = spec.get("tape", "auto")
            if tape == "auto":
                if not loaded:
                    raise RuntimeError("Bandbreite nicht erkannt – bitte in den Einstellungen wählen.")
                tape = loaded
            tape = float(tape)
            if loaded and loaded != tape:
                raise RuntimeError(f"Eingelegt ist {loaded:g} mm-Band, gewählt sind {tape:g} mm. "
                                   "Band wechseln oder „Automatisch“ wählen.")
            images, warnings, values, _ = layout.render_all(spec, tape, only_selected=True)
            if not images:
                raise RuntimeError("Keine Etiketten ausgewählt.")
            copies = max(1, min(99, int(spec.get("copies", 1))))
            mirror = bool(self.settings.get("mirror"))
            pages = []
            for img in images:
                lines = render.to_raster_lines(img, tape, mirror=mirror)
                pages += [lines] * copies
            cut = spec.get("cut", "full")
            opts = dict(
                media_type=st.media_type_code or 0x01,
                margin_dots=layout.margin_dots(spec),
                auto_cut=cut != "none",
                half_cut=cut == "half",
            )
            total = len(pages)
            log(f"Drucke {total} Etikett(en) auf {tape:g} mm …")
            # Standard: alles in EINEM Auftrag -> nur am Anfang ein Vorlauf-Stück,
            # dazwischen wird direkt geschnitten. "separate_jobs" = alter Weg (jedes Etikett einzeln).
            if not spec.get("separate_jobs") and total > 1:
                job = protocol.build_multi_job(pages, tape, **opts)
                res = p.print_job(job, expect=total)
                self._check(res, messages, f"{total} Etiketten")
            else:
                for i, lines in enumerate(pages, 1):
                    res = p.print_job(protocol.build_job(lines, tape, **opts))
                    self._check(res, messages, f"Etikett {i}/{total}")
        if len(messages) > 3 and all(m.endswith(": gedruckt") for m in messages):
            messages = [f"{len(messages)} Etiketten gedruckt"]
        log("Fertig: " + " | ".join(messages))
        try:
            self.add_history(original, images, values, tape, total)
        except Exception as e:  # noqa: BLE001
            log(f"Verlauf konnte nicht gespeichert werden: {e}")
        return {"ok": True, "messages": messages, "warnings": warnings, "status": self.status}

    @staticmethod
    def _check(res, messages: list[str], what: str) -> None:
        if res is None:
            messages.append(f"{what}: gesendet (keine Rückmeldung)")
        elif not res.ok:
            raise RuntimeError(f"{what}: " + ", ".join(res.errors or [res.status_type]))
        else:
            messages.append(f"{what}: gedruckt")

    # --- Vorschau (im Web-Thread, ohne Drucker) ---------------------------------

    def preview(self, spec: dict) -> dict:
        spec = self._prep(spec)
        tape = spec.get("tape", "auto")
        if tape == "auto":
            tape = self.status.get("tape_mm") or 12
        tape = float(tape)
        left, pins = protocol.tape_spec(tape)
        images, warnings, values, _ = layout.render_all(spec, tape)
        selected = sum(1 for r in layout.series_rows(spec) if r.get("on", True))
        out = [_png(img) for img in images[:300]]
        w = images[0].width
        margin = layout.margin_dots(spec)
        return {
            "images": out,
            "count": len(images),
            "values": values[:300],
            "selected": selected,
            "copies": int(spec.get("copies", 1)),
            "tape_mm": tape,
            "pins": pins,
            "tape_px": round(tape * layout.MM),
            "width_px": w,
            "content_mm": round(w / layout.MM, 1),
            "margin_px": margin,
            "length_mm": round(layout.total_length_mm(spec, w), 1),
            "warnings": warnings,
        }

    # --- Verlauf -------------------------------------------------------------------

    def add_history(self, spec: dict, images, values, tape: float, total: int) -> None:
        self.history.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        vals = [v for v in values if v is not None]
        title = _title(spec, vals)
        entry = {
            "id": f"{stamp}-{int(time.time() * 1000) % 1000:03d}",
            "time": time.strftime("%d.%m.%Y %H:%M"),
            "title": title,
            "count": total,
            "labels": len(images),
            "tape_mm": tape,
            "thumb": _png(images[0]),
            "spec": spec,
        }
        (self.history / f"{entry['id']}.json").write_text(json.dumps(entry, ensure_ascii=False))
        files = sorted(self.history.glob("*.json"))
        for old in files[:-300]:  # höchstens 300 Einträge behalten
            old.unlink()

    def list_history(self) -> list[dict]:
        if not self.history.is_dir():
            return []
        out = []
        for f in sorted(self.history.glob("*.json"), reverse=True):
            try:
                e = json.loads(f.read_text())
                e.pop("spec", None)
                out.append(e)
            except Exception:  # noqa: BLE001
                continue
        return out

    def _history_path(self, hid: str) -> Path:
        if not re.fullmatch(r"[\w-]+", hid or ""):
            raise ValueError("ungültiger Eintrag")
        return self.history / f"{hid}.json"

    # --- Vorlagen ----------------------------------------------------------------

    def _tpl_path(self, name: str) -> Path:
        safe = re.sub(r"[^\w äöüÄÖÜß.-]", "_", name).strip()[:80] or "Vorlage"
        return self.templates / f"{safe}.json"

    def list_templates(self) -> list[str]:
        if not self.templates.is_dir():
            return []
        return sorted(p.stem for p in self.templates.glob("*.json"))


def pick_default_font(fonts: list) -> str:
    """SRHHead/SRHHeadline in der Regular-Schnitt bevorzugen."""
    srh = [f for f in fonts if f.lower().replace(" ", "").replace("-", "").startswith("srhhead")]
    if not srh:
        return ""
    def score(name: str) -> int:
        n = name.lower().replace("-", " ")
        if any(w in n.split() or n.endswith(w) for w in ("rg", "regular", "reg", "book", "roman")):
            return 0
        if not any(w in n for w in ("bd", "bold", "black", "light", "lt", "it", "italic", "medium", "md", "semi", "thin")):
            return 1
        return 2
    return sorted(srh, key=lambda f: (score(f), len(f)))[0]


def _png(img) -> str:
    buf = io.BytesIO()
    img.convert("1").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _title(spec: dict, values: list) -> str:
    texts = []
    for it in spec.get("items", []):
        t = it.get("text") if it.get("type") in ("text", "number") else it.get("data") if it.get("type") in ("qr", "barcode") else None
        if t and t.strip() and t.strip() != "{n}":
            texts.append(t.replace("{n}", "#").split("\n")[0].strip())
    title = " · ".join(texts[:2])[:60]
    if values:
        rng = values[0] if len(values) == 1 else f"{values[0]} – {values[-1]}"
        title = f"{rng}  {title}".strip()
    return title or "Etikett"


LOGIN_PAGE = '<!doctype html><html lang="de"><head><meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1"><title>Etiketten-Studio</title>\n<link href="https://fonts.googleapis.com/css2?family=Montserrat:wght@700;800&family=Open+Sans:wght@400;600&display=swap" rel="stylesheet">\n<script>try{if((localStorage.getItem("ptouch-theme")||"dark")==="dark")document.documentElement.dataset.theme="dark"}catch(e){document.documentElement.dataset.theme="dark"}</script>\n<style>\nbody{margin:0;min-height:100vh;display:grid;place-items:center;background:#FFFFFF;color:#1C2B33;font:16px/26px "Open Sans",-apple-system,sans-serif}\n.card{background:#FFF2B2;border:1px solid #1C2B33;border-radius:20px;padding:32px;width:min(380px,90vw)}\nh1{font:800 28px/36px "Montserrat",sans-serif;margin:0 0 8px}\np{margin:0 0 16px;color:#49555C;font-size:13px;line-height:18px}\ninput{width:100%;box-sizing:border-box;font:700 28px/36px "Montserrat",sans-serif;letter-spacing:.3em;text-align:center;padding:8px 12px;border:1px solid #1C2B33;border-radius:12px;background:#FFFFFF}\nbutton{margin-top:16px;width:100%;font:700 16px/20px "Montserrat",sans-serif;background:#B4E600;color:#1C2B33;border:1px solid #1C2B33;border-radius:12px;padding:12px}\n.err{margin-top:12px;font-weight:600;min-height:20px}\n[data-theme=dark] body{background:#1C2B33;color:#FFF2B2}[data-theme=dark] .card{background:#263A45;border-color:#7F929C}[data-theme=dark] p{color:#C6C092}[data-theme=dark] input{background:#1C2B33;color:#FFF2B2;border-color:#7F929C}\n</style></head><body><form class="card" id="f">\n<h1>Etiketten-Studio</h1><p>Zugangscode eingeben. Er steht auf dem Mac im Studio unter Druck → iPad &amp; andere Geräte.</p>\n<input id="pin" inputmode="numeric" autocomplete="one-time-code" maxlength="6" autofocus>\n<button>Öffnen</button><div class="err" id="e"></div></form>\n<script>\ndocument.getElementById("f").onsubmit = async ev => {\n  ev.preventDefault();\n  const r = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ pin: document.getElementById("pin").value.trim() }) });\n  const d = await r.json();\n  if (d.ok) location.href = "/"; else document.getElementById("e").textContent = d.error || "Falscher Code.";\n};\n</script></body></html>'


def make_handler(studio: Studio):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # Zugriffe nicht protokollieren
            pass

        def _local(self) -> bool:
            return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _authed(self) -> bool:
            if self._local():
                return True
            if not studio.lan_enabled:
                return False
            c = SimpleCookie(self.headers.get("Cookie") or "").get("ptouch_auth")
            return bool(c) and hmac.compare_digest(c.value, studio.lan_token())

        def _html(self, html: str, code: int = 200):
            body = html.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _login(self, data: dict):
            ip = self.client_address[0]
            now = time.time()
            fails = [t for t in studio.login_fail.get(ip, []) if now - t < 600]
            if len(fails) >= 8:
                return self._json({"ok": False, "error": "Zu viele Versuche – bitte 10 Minuten warten."}, 429)
            if studio.lan_enabled and hmac.compare_digest(str(data.get("pin", "")), str(studio.settings.get("lan_pin"))):
                studio.login_fail.pop(ip, None)
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Set-Cookie", f"ptouch_auth={studio.lan_token()}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax")
                self.end_headers()
                self.wfile.write(body)
                log(f"Gerät {ip} hat sich angemeldet.")
                return None
            fails.append(now)
            studio.login_fail[ip] = fails
            return self._json({"ok": False, "error": "Falscher Code."}, 403)

        def _json(self, data, code: int = 200):
            body = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def _file(self, path: Path, ctype: str):
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authed():
                if u.path.startswith("/api/"):
                    return self._json({"error": "Zugangscode nötig"}, 401)
                return self._html(LOGIN_PAGE, 200 if studio.lan_enabled else 403)
            try:
                if u.path == "/api/lan":
                    return self._json(studio.lan_info(self._local()))
                if u.path in ("/", "/index.html"):
                    return self._file(STATIC / "index.html", "text/html; charset=utf-8")
                if u.path == "/api/config":
                    return self._json({
                        "fonts": list(layout.list_fonts().keys()),
                        "tapes": list(protocol.TAPE_SPECS.keys()),
                        "settings": studio.settings,
                        "transport": studio.transport,
                        "status": studio.status,
                        "templates": studio.list_templates(),
                        "defaults": layout.DEFAULT_SPEC,
                        "client_local": self._local(),
                    })
                if u.path == "/api/status":
                    if q.get("refresh"):
                        return self._json(studio.submit(studio.do_status, timeout=90))
                    return self._json({**studio.status, "busy": studio.busy})
                if u.path == "/api/template":
                    p = studio._tpl_path(q.get("name", [""])[0])
                    return self._json(json.loads(p.read_text()))
                if u.path == "/api/history":
                    return self._json(studio.list_history())
                if u.path == "/api/history/item":
                    p = studio._history_path(q.get("id", [""])[0])
                    return self._json(json.loads(p.read_text()))
                self._json({"error": "nicht gefunden"}, 404)
            except Exception as e:  # noqa: BLE001
                self._json({"error": str(e)}, 500)

        def do_POST(self):
            u = urlparse(self.path)
            try:
                data = self._body()
                if u.path == "/api/login":
                    return self._login(data)
                if not self._authed():
                    return self._json({"error": "Zugangscode nötig"}, 401)
                if u.path in ("/api/quit", "/api/lan") and not self._local():
                    return self._json({"error": "Nur direkt am Mac möglich."}, 403)
                if u.path == "/api/lan":
                    studio.set_lan(data.get("enabled"), bool(data.get("new_pin")))
                    return self._json(studio.lan_info(True))
                if u.path == "/api/preview":
                    return self._json(studio.preview(data))
                if u.path == "/api/print":
                    try:
                        return self._json(studio.submit(lambda: studio.do_print(data)))
                    except Exception as e:  # noqa: BLE001
                        return self._json({"ok": False, "error": str(e), "status": studio.status})
                if u.path == "/api/template":
                    studio.templates.mkdir(exist_ok=True)
                    p = studio._tpl_path(str(data.get("name", "")))
                    p.write_text(json.dumps(data.get("spec", {}), ensure_ascii=False, indent=1))
                    return self._json({"ok": True, "templates": studio.list_templates()})
                if u.path == "/api/template/delete":
                    p = studio._tpl_path(str(data.get("name", "")))
                    if p.exists():
                        p.unlink()
                    return self._json({"ok": True, "templates": studio.list_templates()})
                if u.path == "/api/settings":
                    data = {k: v for k, v in data.items() if not k.startswith("lan")}
                    return self._json(studio.save_settings(data))
                if u.path == "/api/history/delete":
                    p = studio._history_path(str(data.get("id", "")))
                    if p.exists():
                        p.unlink()
                    return self._json({"ok": True})
                if u.path == "/api/quit":
                    self._json({"ok": True})
                    studio.stop.set()
                    return
                self._json({"error": "nicht gefunden"}, 404)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    return Handler


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="ptouch-studio")
    ap.add_argument("--home", default=".", help="Ordner für Vorlagen und Einstellungen")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)

    studio = Studio(Path(args.home).resolve())
    studio.lan_setup(args.port, make_handler(studio))
    server = None
    for attempt in range(2):
        try:
            # Port prüfen; der eigentliche Server startet danach über studio.bind()
            probe = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(studio))
            probe.server_close()
            server = True
            break
        except OSError:
            if attempt:
                break
            # läuft noch ein älteres Studio? Dann beenden, damit die neue Version startet
            log("Beende das bereits laufende Studio …")
            try:
                import urllib.request
                req = urllib.request.Request(f"http://127.0.0.1:{args.port}/api/quit", b"{}",
                                             {"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=5).read()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)
    if server is None:
        sys.exit(f"Port {args.port} ist belegt – bitte das andere Studio-Fenster schließen und neu starten.")
    url = f"http://127.0.0.1:{args.port}/"
    studio.bind()
    log(f"Etiketten-Studio läuft: {url}  (Verbindung: {studio.transport})")
    log("Zum Beenden dieses Fenster schließen oder im Studio auf „Beenden“ klicken.")
    if not args.no_browser:
        webbrowser.open(url)
    # erste Statusabfrage im Hintergrund anstoßen
    threading.Thread(target=lambda: studio.submit(studio.do_status, timeout=120), daemon=True).start()
    try:
        studio.run_worker()
    except KeyboardInterrupt:
        pass
    if studio.server is not None:
        studio.server.shutdown()
    studio._keep_awake(False)
    log("Studio beendet.")


if __name__ == "__main__":
    main()
