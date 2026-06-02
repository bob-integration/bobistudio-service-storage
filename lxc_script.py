# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# Storage — web file manager over the shared media volume.
# ─────────────────────────────────────────────────────────────────────────────
import json, os, signal, subprocess, threading, time, urllib.request, tarfile, shutil, secrets
from http.server import HTTPServer, BaseHTTPRequestHandler

CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

MEDIA_DIR  = CONFIG.get("media_dir") or "/mnt/media"
HTTP_PORT  = int(CONFIG.get("http_port") or 8090)
FB_VERSION = CONFIG.get("filebrowser_version") or "2.31.2"

BIN_PATH  = "/usr/local/bin/filebrowser"
DB_PATH   = "/opt/filebrowser.db"
CRED_PATH = "/opt/filebrowser_cred.json"
DL_URL    = "https://github.com/filebrowser/filebrowser/releases/download/v%s/linux-amd64-filebrowser.tar.gz" % FB_VERSION

state = {{"running": False, "error": None, "plugin_version": PLUGIN_VERSION,
         "http_port": HTTP_PORT, "media_dir": MEDIA_DIR, "files": 0, "bytes": 0,
         "username": "", "password": ""}}


def ensure_credentials():
    try:
        if os.path.exists(CRED_PATH):
            with open(CRED_PATH) as f:
                c = json.load(f)
            if c.get("username") and c.get("password"):
                return c["username"], c["password"]
    except Exception:
        pass
    user, pw = "admin", secrets.token_urlsafe(12)
    try:
        with open(CRED_PATH, "w") as f:
            json.dump({{"username": user, "password": pw}}, f)
        os.chmod(CRED_PATH, 0o600)
    except Exception:
        pass
    return user, pw


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.end_headers(); self.wfile.write(json.dumps(state).encode())
    def log_message(self, *a): pass

def _safe_path(rel):
    target = os.path.realpath(os.path.join(MEDIA_DIR, rel.lstrip("/")))
    if not target.startswith(os.path.realpath(MEDIA_DIR)):
        raise ValueError("path traversal refusé")
    return target


class ControlHandler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/state":
            self._json(200, state)
        elif path == "/files":
            rel = (qs.get("path") or [""])[0]
            try:
                target = _safe_path(rel)
                if not os.path.isdir(target):
                    self._json(400, {{"error": "pas un dossier"}}); return
                items = []
                for name in sorted(os.listdir(target)):
                    full = os.path.join(target, name)
                    try:
                        st = os.stat(full)
                        items.append({{
                            "name": name,
                            "type": "dir" if os.path.isdir(full) else "file",
                            "size": st.st_size,
                            "mtime": st.st_mtime,
                            "ctime": st.st_ctime,
                            "ext": os.path.splitext(name)[1].lower(),
                        }})
                    except OSError:
                        pass
                items.sort(key=lambda x: (0 if x["type"] == "dir" else 1, x["name"].lower()))
                canon = os.path.relpath(target, MEDIA_DIR)
                if canon == ".":
                    canon = ""
                self._json(200, {{"path": canon, "items": items}})
            except ValueError as e:
                self._json(403, {{"error": str(e)}})
            except Exception as e:
                self._json(500, {{"error": str(e)}})
        elif path == "/copyfile":
            src = (qs.get("src") or [""])[0]
            dst = (qs.get("dst") or [""])[0]
            try:
                full_src = _safe_path(src)
                full_dst = _safe_path(dst)
                if not os.path.isfile(full_src):
                    self._json(404, {{"error": "source introuvable"}}); return
                os.makedirs(os.path.dirname(full_dst), exist_ok=True)
                shutil.copy2(full_src, full_dst)
                self._json(200, {{"ok": True}})
            except ValueError as e:
                self._json(403, {{"error": str(e)}})
            except Exception as e:
                self._json(500, {{"error": str(e)}})
        elif path == "/readjson":
            rel = (qs.get("path") or [""])[0]
            try:
                full = _safe_path(rel)
                if not os.path.isfile(full):
                    self._json(404, {{"error": "fichier introuvable"}}); return
                with open(full, encoding="utf-8") as f:
                    data = json.load(f)
                self._json(200, data)
            except ValueError as e:
                self._json(403, {{"error": str(e)}})
            except Exception as e:
                self._json(500, {{"error": str(e)}})
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else {{}}

        if self.path == "/mkdir":
            rel = body.get("path", "")
            try:
                target = _safe_path(rel)
                os.makedirs(target, exist_ok=True)
                self._json(200, {{"ok": True}})
            except ValueError as e:
                self._json(403, {{"error": str(e)}})
            except Exception as e:
                self._json(500, {{"error": str(e)}})
        elif self.path == "/delete":
            rel = body.get("path", "")
            try:
                target = _safe_path(rel)
                if os.path.realpath(target) == os.path.realpath(MEDIA_DIR):
                    self._json(400, {{"error": "suppression de la racine interdite"}}); return
                if os.path.isdir(target):
                    shutil.rmtree(target)
                else:
                    os.remove(target)
                self._json(200, {{"ok": True}})
            except ValueError as e:
                self._json(403, {{"error": str(e)}})
            except Exception as e:
                self._json(500, {{"error": str(e)}})
        else:
            self.send_response(404); self.end_headers()

    def log_message(self, *a): pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()


def ensure_binary():
    if os.path.exists(BIN_PATH) and os.access(BIN_PATH, os.X_OK):
        return True
    try:
        print("Downloading filebrowser v%s" % FB_VERSION)
        tmp = "/tmp/filebrowser.tar.gz"
        with urllib.request.urlopen(DL_URL, timeout=60) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        with tarfile.open(tmp, "r:gz") as tar:
            member = next((m for m in tar.getmembers() if os.path.basename(m.name) == "filebrowser"), None)
            if not member:
                state["error"] = "filebrowser binary missing from archive"; return False
            member.name = os.path.basename(member.name)
            tar.extract(member, "/usr/local/bin")
        os.chmod(BIN_PATH, 0o755)
        return True
    except Exception as e:
        state["error"] = "filebrowser download failed: %s (internet access?)" % e
        print(state["error"]); return False


def poll_usage():
    while True:
        time.sleep(5)
        try:
            n = 0; total = 0
            for root, _dirs, files in os.walk(MEDIA_DIR):
                for fn in files:
                    n += 1
                    try: total += os.path.getsize(os.path.join(root, fn))
                    except Exception: pass
            state["files"] = n; state["bytes"] = total
        except Exception:
            pass


def main():
    try: os.makedirs(MEDIA_DIR, exist_ok=True)
    except Exception: pass
    user, pw = ensure_credentials()
    state["username"] = user
    state["password"] = pw
    threading.Thread(target=poll_usage, daemon=True).start()
    if not ensure_binary():
        while True: time.sleep(5)
    if not os.path.exists(DB_PATH):
        subprocess.run([BIN_PATH, "config", "init", "-d", DB_PATH],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([BIN_PATH, "config", "set", "--auth.method=json",
                    "--address", "0.0.0.0", "--port", str(HTTP_PORT),
                    "--root", MEDIA_DIR, "-d", DB_PATH],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    add = subprocess.run([BIN_PATH, "users", "add", user, pw, "--perm.admin", "-d", DB_PATH],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if add.returncode != 0:
        subprocess.run([BIN_PATH, "users", "update", user, "--password", pw, "-d", DB_PATH],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while True:
        print("Starting filebrowser on :%d (root=%s)" % (HTTP_PORT, MEDIA_DIR))
        proc = subprocess.Popen([BIN_PATH, "-d", DB_PATH])
        state["running"] = True; state["error"] = None
        proc.wait()
        state["running"] = False
        print("filebrowser exited, restarting in 2s")
        time.sleep(2)


if __name__ == "__main__":
    main()