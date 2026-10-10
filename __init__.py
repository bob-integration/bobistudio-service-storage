# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Service `storage` : l'INFRASTRUCTURE de stockage des médias.

Deux choses, et rien d'autre (le travail SUR les médias est dans `media_manager`) :

1. **Volumes locaux** — le `media_mount` de chaque nœud (lecture seule ici : occupation, état).
2. **Connexions réseau** (SMB/NFS) et **accès par dossier**.
   - Une connexion (serveur + partage + compte de service) est montée, TOUJOURS en lecture
     seule, sur l'orchestrateur (pour gérer et parcourir sans passer par un nœud) et sur les
     nœuds qui ont la capacité `media` — ceux-là seuls peuvent faire tourner un plugin média.
   - Un ACCÈS donne UN dossier d'une connexion à UN projet, ou à tous. C'est un geste MANUEL :
     sur un serveur tiers on ne crée rien, on pointe un dossier existant. Un projet peut en
     avoir plusieurs.
   - Un conteneur du projet P voit, sous /mnt/ext, les dossiers accordés à P et ceux accordés
     à tous — par des binds posés SUR LE NŒUD (cf. mount_reconcile.py) : le cloisonnement ne
     dépend pas du plugin. Un utilisateur voit les dossiers des projets dont il est membre ;
     qui a `settings.edit` voit les connexions entières (il faut bien pointer les dossiers).

On ne LIT jamais un média depuis un partage : on y navigue, et charger = copier en local.

Historique : ce service était un conteneur Filebrowser de l'époque Proxmox (VMID, LXC, un
volume unique) — cassé depuis le passage en full-Docker, retiré le 2026-10-10.
"""
import datetime
import json
import logging
import os
import re
import shlex
import subprocess
import threading

log = logging.getLogger(__name__)

PLUGIN_VERSION = "1.0.0"

ORCH_BASE = "/mnt/bobi-ext"         # orchestrateur : <base>/conn/<id>
NODE_BASE = "/srv/bobi-ext"         # nœud : conn/<id> + views/<portée>/<entrée>
CRED_DIR = "/etc/bobi/storage"
CONTAINER_MOUNT = "/mnt/ext"        # ce que voit un conteneur média
SCOPE_ALL = "all"                   # portée d'un conteneur hors projet
RECONCILE_EVERY_S = 60

_HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(_HERE, "mount_reconcile.py"), encoding="utf-8") as _f:
    _RECONCILE_SRC = _f.read()

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TYPES = ("cifs", "nfs")


# ─── Base ─────────────────────────────────────────────────────────────────────
def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _ensure_tables():
    from app.database import get_db
    with get_db() as db:
        db.execute("CREATE TABLE IF NOT EXISTS storage_connections ("
                   "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, type TEXT NOT NULL, "
                   "server TEXT NOT NULL, share TEXT NOT NULL, options TEXT, username TEXT, "
                   "domain TEXT, secret TEXT, created_at TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS storage_grants ("
                   "id INTEGER PRIMARY KEY AUTOINCREMENT, conn_id INTEGER NOT NULL, "
                   "path TEXT NOT NULL DEFAULT '', project_id INTEGER, label TEXT, created_at TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS storage_mount_state ("
                   "conn_id INTEGER NOT NULL, target TEXT NOT NULL, state TEXT, code TEXT, "
                   "detail TEXT, checked_at TEXT, PRIMARY KEY (conn_id, target))")
        _migrate_ext_shares(db)
        db.commit()


def _migrate_ext_shares(db):
    """Reprise des partages de l'ancien modèle (`ext_shares` du gestionnaire de médias, monté
    sur l'orchestrateur seul, ACL par utilisateur/projet sur le partage ENTIER). Idempotent :
    une ligne reprise est marquée `migrated_to`. Les ACL par UTILISATEUR n'ont pas d'équivalent
    (l'accès passe désormais par l'appartenance au projet) : on le DIT, on ne les jette pas
    en silence."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "ext_shares" not in tables:
        return
    cols = [r[1] for r in db.execute("PRAGMA table_info(ext_shares)")]
    if "migrated_to" not in cols:
        db.execute("ALTER TABLE ext_shares ADD COLUMN migrated_to INTEGER")
    rows = [dict(r) for r in db.execute("SELECT * FROM ext_shares WHERE migrated_to IS NULL")]
    for s in rows:
        server, share = _split_remote(s.get("type"), s.get("remote") or "")
        if not server:
            continue
        cur = db.execute("INSERT INTO storage_connections (name,type,server,share,options,username,"
                         "secret,created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (s["name"], s["type"], server, share, s.get("options"), s.get("username"),
                          s.get("password"), _now()))
        cid = cur.lastrowid
        acl = [dict(r) for r in db.execute("SELECT * FROM ext_share_acl WHERE share_id=?", (s["id"],))] \
            if "ext_share_acl" in tables else []
        projects = [a["project_id"] for a in acl if a.get("project_id") is not None]
        users = [a["user_id"] for a in acl if a.get("user_id") is not None]
        for pid in projects:
            db.execute("INSERT INTO storage_grants (conn_id,path,project_id,label,created_at) "
                       "VALUES (?,?,?,?,?)", (cid, "", pid, s["name"], _now()))
        if not acl:      # partage « ouvert » dans l'ancien modèle → accordé à tous
            db.execute("INSERT INTO storage_grants (conn_id,path,project_id,label,created_at) "
                       "VALUES (?,?,?,?,?)", (cid, "", None, s["name"], _now()))
        db.execute("UPDATE ext_shares SET migrated_to=? WHERE id=?", (cid, s["id"]))
        if users:
            log.warning("storage: partage « %s » repris — %d autorisation(s) par UTILISATEUR "
                        "sans équivalent (l'accès passe par les projets) : à redonner par projet.",
                        s["name"], len(users))
            try:
                from app.database import db_add_alert
                db_add_alert("alert.storage.acl_users_non_reprises", "warning", kind="disk",
                             params={"name": s["name"], "n": len(users)})
            except Exception:
                pass


def _split_remote(type_, remote):
    """'//srv/partage/sous' → ('srv', 'partage/sous') ; 'srv:/export' → ('srv', '/export')."""
    remote = (remote or "").strip()
    if type_ == "nfs":
        if ":" not in remote:
            return "", ""
        h, p = remote.split(":", 1)
        return h, p
    r = remote.lstrip("/").replace("\\", "/")
    if "/" not in r:
        return "", ""
    h, p = r.split("/", 1)
    return h, p.strip("/")


def _remote(c):
    if c["type"] == "nfs":
        return "%s:%s" % (c["server"], "/" + c["share"].lstrip("/"))
    return "//%s/%s" % (c["server"], c["share"].strip("/"))


def _connections(with_secret=False):
    from app.database import get_db
    _ensure_tables()
    with get_db() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM storage_connections ORDER BY name")]
    for r in rows:
        r["remote"] = _remote(r)
        r["has_secret"] = bool(r.get("secret"))
        if not with_secret:
            r.pop("secret", None)
    return rows


def _connection(cid, with_secret=False):
    return next((c for c in _connections(with_secret) if c["id"] == cid), None)


def _grants():
    from app.database import get_db
    _ensure_tables()
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM storage_grants ORDER BY id")]


def _clean_rel(path):
    """Chemin relatif propre, sans remontée. ValueError sinon."""
    parts = [p for p in (path or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("chemin invalide")
    return "/".join(parts)


def _slug(s):
    return _SLUG_RE.sub("-", (s or "").strip()).strip("-.") or "dossier"


def _grant_label(g, conns):
    if (g.get("label") or "").strip():
        return g["label"].strip()
    c = conns.get(g["conn_id"]) or {}
    leaf = (g.get("path") or "").rstrip("/").split("/")[-1]
    return "%s — %s" % (c.get("name") or "?", leaf) if leaf else (c.get("name") or "?")


# ─── Vues : ce que voit un conteneur, par portée ──────────────────────────────
def _scope_for_project(pid):
    return "p%d" % int(pid) if pid else SCOPE_ALL


def _views():
    """{portée: {entrée: "<conn_id>/<chemin>"}} pour TOUTES les portées (une par projet + `all`).
    Un projet sans accès propre a quand même sa portée : elle porte les dossiers accordés à tous,
    et elle doit exister avant le `docker run` de son premier conteneur."""
    from app.database import db_get_projects
    conns = {c["id"]: c for c in _connections()}
    grants = [g for g in _grants() if g["conn_id"] in conns]
    scopes = {SCOPE_ALL: None}
    for p in db_get_projects() or []:
        scopes[_scope_for_project(p["id"])] = p["id"]
    out = {}
    for scope, pid in scopes.items():
        entries, used = {}, set()
        for g in grants:
            if g["project_id"] is not None and g["project_id"] != pid:
                continue
            name = _slug(_grant_label(g, conns))
            base, n = name, 2
            while name in used:
                name = "%s-%d" % (base, n); n += 1
            used.add(name)
            entries[name] = "%d/%s" % (g["conn_id"], g["path"]) if g["path"] else str(g["conn_id"])
        out[scope] = entries
    return out


def container_entry(grant_id, project_id):
    """Chemin, DANS un conteneur de `project_id`, du dossier accordé `grant_id` — None si ce
    conteneur ne le voit pas. Sert au gestionnaire de médias (transcodage d'un fichier externe)."""
    g = next((x for x in _grants() if x["id"] == grant_id), None)
    if not g:
        return None
    scope = _scope_for_project(project_id)
    src = "%d/%s" % (g["conn_id"], g["path"]) if g["path"] else str(g["conn_id"])
    for entry, s in (_views().get(scope) or {}).items():
        if s == src:
            return CONTAINER_MOUNT + "/" + entry
    return None


def container_mount(node, project_id):
    """Montage à ajouter au `docker run` d'un conteneur média, ou None si le nœud n'a pas la
    capacité `media`. `ro,rslave` : les dossiers accordés APRÈS le démarrage apparaissent."""
    from app import node_driver
    if "media" not in node_driver.node_capabilities(node):
        return None
    kick()
    return {"host": "%s/views/%s" % (NODE_BASE, _scope_for_project(project_id)),
            "container": CONTAINER_MOUNT, "options": "ro,rslave"}


# ─── Réconciliation (orchestrateur + nœuds) ───────────────────────────────────
def _desired(with_views):
    conns = []
    for c in _connections(with_secret=True):
        cred = None
        if c["type"] == "cifs" and (c.get("username") or c.get("secret")):
            cred = {"username": c.get("username") or "", "password": c.get("secret") or "",
                    "domain": c.get("domain") or ""}
        conns.append({"id": c["id"], "type": c["type"], "remote": c["remote"],
                      "options": c.get("options") or "", "cred": cred})
    return {"conns": conns, "views": _views() if with_views else {}}


def _apply_local(want):
    """Orchestrateur : même script, exécuté ici (le processus tient déjà les droits de montage)."""
    import sys as _sys
    want = dict(want, base=ORCH_BASE, cred_dir=CRED_DIR)
    try:
        r = subprocess.run([_sys.executable, "-c", _RECONCILE_SRC],
                           input=json.dumps(want), capture_output=True, text=True, timeout=180)
    except Exception as e:
        return None, str(e)
    if r.returncode != 0:
        return None, (r.stderr or r.stdout)[-400:]
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]), None
    except Exception:
        return None, (r.stdout or r.stderr)[-400:]


def _apply_node(node, want):
    from app import node_driver
    want = dict(want, base=NODE_BASE, cred_dir=CRED_DIR)
    rc, out, err = node_driver.host_exec(node, "python3 -c " + shlex.quote(_RECONCILE_SRC),
                                         input_data=json.dumps(want), timeout=180)
    if rc != 0:
        return None, (err or out or "rc=%s" % rc)[-400:]
    try:
        return json.loads(out.strip().splitlines()[-1]), None
    except Exception:
        return None, (out or err)[-400:]


def _record(target, res, err, conn_ids):
    from app.database import get_db
    now = _now()
    with get_db() as db:
        if conn_ids:
            db.execute("DELETE FROM storage_mount_state WHERE target=? AND conn_id NOT IN (%s)"
                       % ",".join("?" * len(conn_ids)), [target] + list(conn_ids))
        else:
            db.execute("DELETE FROM storage_mount_state WHERE target=?", (target,))
        for cid in conn_ids:
            if res is None:
                st = {"state": "error", "code": "agent", "detail": err}
            else:
                st = (res.get("conns") or {}).get(str(cid)) or {"state": "error", "code": "other"}
            db.execute("INSERT OR REPLACE INTO storage_mount_state (conn_id,target,state,code,detail,"
                       "checked_at) VALUES (?,?,?,?,?,?)",
                       (cid, target, st.get("state"), st.get("code"), (st.get("detail") or "")[:300], now))
        db.commit()


_view_state = {}           # target → {clé de vue: état}, dernier passage (mémoire, affichage)
_extra = {}                # target → {tools, propagation}
_lock = threading.Lock()
_kick = threading.Event()
_started = False


def _media_nodes():
    from app.database import db_get_nodes
    from app import node_driver
    out = []
    for n in db_get_nodes() or []:
        if n.get("host") and n.get("agent_url") and "media" in node_driver.node_capabilities(n):
            out.append(n)
    return out


def reconcile_once():
    """Un passage complet : orchestrateur, puis chaque nœud média joignable. Un nœud qui a
    PERDU la capacité `media` mais garde des montages (état en base) reçoit un état vide, qui
    les démonte — et lui seul : on ne touche pas aux nœuds qui n'ont jamais rien eu."""
    from app.database import get_db, db_get_nodes
    with _lock:
        _ensure_tables()
        conn_ids = [c["id"] for c in _connections()]
        res, err = _apply_local(_desired(with_views=False))
        _record("orch", res, err, conn_ids)
        _extra["orch"] = {"tools": (res or {}).get("tools"), "error": err}

        media = {n["id"]: n for n in _media_nodes()}
        with get_db() as db:
            had = {int(r[0][5:]) for r in db.execute(
                "SELECT DISTINCT target FROM storage_mount_state WHERE target LIKE 'node:%'")}
        want_media = _desired(with_views=True)
        for n in db_get_nodes() or []:
            nid = n["id"]
            if nid in media:
                if n.get("status") not in (None, "up"):
                    continue          # nœud absent : on garde son dernier état, on réessaiera
                res, err = _apply_node(n, want_media)
                _record("node:%d" % nid, res, err, conn_ids)
                _view_state["node:%d" % nid] = (res or {}).get("views") or {}
                _extra["node:%d" % nid] = {"tools": (res or {}).get("tools"),
                                           "propagation": (res or {}).get("propagation"), "error": err}
            elif nid in had and n.get("agent_url"):
                res, err = _apply_node(n, {"conns": [], "views": {}})
                if res is not None:
                    _record("node:%d" % nid, res, err, [])
                    _view_state.pop("node:%d" % nid, None)
                    _extra.pop("node:%d" % nid, None)


def kick():
    """Demande un passage de réconciliation au plus tôt (après une modification)."""
    _kick.set()


def _loop():
    while True:
        try:
            reconcile_once()
        except Exception:
            log.exception("storage: réconciliation échouée")
        _kick.wait(RECONCILE_EVERY_S)
        _kick.clear()


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, name="storage-reconcile", daemon=True).start()


# ─── Lecture (orchestrateur) ──────────────────────────────────────────────────
def _orch_path(cid, rel=""):
    base = os.path.realpath("%s/conn/%d" % (ORCH_BASE, cid))
    full = os.path.realpath(os.path.join(base, _clean_rel(rel)))
    if full != base and not full.startswith(base + os.sep):
        raise ValueError("hors racine")
    return base, full


def _list_dir(full, dirs_only=False):
    items = []
    with os.scandir(full) as it:
        for e in it:
            if e.name.startswith("."):
                continue
            try:
                is_dir = e.is_dir()
                if dirs_only and not is_dir:
                    continue
                st = e.stat()
                items.append({"name": e.name, "type": "dir" if is_dir else "file",
                              "size": 0 if is_dir else st.st_size, "mtime": int(st.st_mtime),
                              "ext": "" if is_dir else os.path.splitext(e.name)[1].lower()})
            except OSError:
                continue
    items.sort(key=lambda x: (0 if x["type"] == "dir" else 1, x["name"].lower()))
    return items


def visible_folders(user, project_id=None):
    """Dossiers accordés que `user` peut parcourir. `project_id` restreint à un projet (vue d'un
    plugin rattaché) ; sinon tous les projets dont il est membre + ceux accordés à tous."""
    from app.auth import has_perm
    from app.database import db_user_projects, db_get_projects
    if not user:
        return []
    conns = {c["id"]: c for c in _connections()}
    names = {p["id"]: p["name"] for p in db_get_projects() or []}
    manager = has_perm("settings.edit")
    member = {p["id"] for p in db_user_projects(user["id"])}
    out = []
    for g in _grants():
        if g["conn_id"] not in conns:
            continue
        pid = g["project_id"]
        if project_id is not None and pid is not None and pid != project_id:
            continue
        if pid is not None and not manager and pid not in member:
            continue
        out.append({"id": g["id"], "name": _grant_label(g, conns), "conn_id": g["conn_id"],
                    "conn_name": conns[g["conn_id"]]["name"], "label": (g.get("label") or "").strip(),
                    "path": g["path"], "project_id": pid, "project": names.get(pid),
                    "type": conns[g["conn_id"]]["type"], "mounted": _orch_mounted(g["conn_id"])})
    return out


def _orch_mounted(cid):
    from app.database import get_db
    with get_db() as db:
        r = db.execute("SELECT state FROM storage_mount_state WHERE conn_id=? AND target='orch'",
                       (cid,)).fetchone()
    return bool(r and r[0] == "mounted")


def folder_path(user, grant_id, rel="", project_id=None):
    """(grant, chemin absolu sur l'orchestrateur) d'un fichier/dossier sous un accès visible.
    Lève PermissionError / ValueError."""
    g = next((x for x in visible_folders(user, project_id) if x["id"] == grant_id), None)
    if not g:
        raise PermissionError("dossier inconnu ou accès refusé")
    gbase = os.path.realpath(_orch_path(g["conn_id"], g["path"])[1])
    full = os.path.realpath(os.path.join(gbase, _clean_rel(rel)))
    if full != gbase and not full.startswith(gbase + os.sep):
        raise ValueError("hors racine")
    return g, full


def node_path(grant, rel):
    """Chemin sur l'HÔTE d'un nœud média du fichier `rel` sous l'accès `grant`."""
    p = "%s/conn/%d" % (NODE_BASE, grant["conn_id"])
    if grant.get("path"):
        p += "/" + grant["path"]
    rel = _clean_rel(rel)
    return p + ("/" + rel if rel else "")


def node_has_conn(node_id, conn_id):
    from app.database import get_db
    with get_db() as db:
        r = db.execute("SELECT state FROM storage_mount_state WHERE conn_id=? AND target=?",
                       (conn_id, "node:%d" % node_id)).fetchone()
    return bool(r and r[0] == "mounted")


def copy_to_node(grant, rel, node, dest_rel):
    """Copie un fichier d'un dossier accordé vers le volume local du nœud — SUR le nœud (le
    partage y est monté) : rien ne transite par l'orchestrateur. N'écrase jamais."""
    from app import node_driver
    mm = ((node.get("media_mount") or "").strip() or "/srv/mxl-media").rstrip("/")
    src = node_path(grant, rel)
    dst = mm + "/" + _clean_rel(dest_rel)
    tmp = dst + ".partial"
    cmd = ("set -e; mkdir -p %s; test ! -e %s; cp --preserve=timestamps %s %s; mv -n %s %s"
           % (shlex.quote(os.path.dirname(dst)), shlex.quote(dst), shlex.quote(src),
              shlex.quote(tmp), shlex.quote(tmp), shlex.quote(dst)))
    rc, out, err = node_driver.host_exec(node, cmd, timeout=6 * 3600)
    if rc != 0:
        node_driver.host_exec(node, "rm -f %s" % shlex.quote(tmp), timeout=20)
    return rc == 0, (err or out or "")[-300:]


# ─── Test d'une connexion (sans l'enregistrer) ────────────────────────────────
def test_connection(c):
    """Monte la connexion dans un dossier temporaire de l'orchestrateur, liste le premier niveau,
    démonte. Même script que la réconciliation — même message d'erreur que celui qu'on verrait."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix="bobi-ext-test-")
    want = {"base": tmp, "cred_dir": tmp + "/cred",
            "conns": [{"id": 0, "type": c["type"], "remote": _remote(c),
                       "options": c.get("options") or "",
                       "cred": ({"username": c.get("username") or "", "password": c.get("secret") or "",
                                 "domain": c.get("domain") or ""}
                                if c["type"] == "cifs" and (c.get("username") or c.get("secret")) else None)}],
            "views": {}}
    try:
        import sys as _sys
        r = subprocess.run([_sys.executable, "-c", _RECONCILE_SRC], input=json.dumps(want),
                           capture_output=True, text=True, timeout=60)
        try:
            res = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:
            return {"ok": False, "code": "other", "detail": (r.stderr or r.stdout)[-300:]}
        st = (res.get("conns") or {}).get("0") or {}
        if st.get("state") != "mounted":
            return {"ok": False, "code": st.get("code") or "other", "detail": st.get("detail") or ""}
        folders = [i["name"] for i in _list_dir(tmp + "/conn/0", dirs_only=True)][:200]
        return {"ok": True, "folders": folders}
    finally:
        subprocess.run(["umount", tmp + "/conn/0"], capture_output=True, timeout=20)
        subprocess.run(["rm", "-rf", "--one-file-system", tmp], capture_output=True, timeout=20)


# ─── Volumes locaux ───────────────────────────────────────────────────────────
def _volumes():
    from app.database import db_get_nodes
    from app import node_driver, node_health
    snaps = (node_health.latest() or {}).get("nodes") or {}
    out = []
    for n in db_get_nodes() or []:
        if not n.get("host"):
            continue
        caps = node_driver.node_capabilities(n)
        disk = ((snaps.get(str(n["id"])) or {}).get("disks") or {}).get("media") or {}
        out.append({"node_id": n["id"], "node": n["name"], "status": n.get("status"),
                    "media": "media" in caps,
                    "path": (n.get("media_mount") or "").strip() or "/srv/mxl-media",
                    "used": disk.get("used"), "total": disk.get("total"), "pct": disk.get("pct"),
                    "agent": bool(n.get("agent_url"))})
    return out


def overview():
    from app.database import get_db, db_get_projects, db_get_nodes
    _ensure_tables()
    conns = _connections()
    by_id = {c["id"]: c for c in conns}
    with get_db() as db:
        states = [dict(r) for r in db.execute("SELECT * FROM storage_mount_state")]
    node_names = {n["id"]: n["name"] for n in db_get_nodes() or []}
    for c in conns:
        c["mounts"] = []
        c["grants"] = []
    for s in states:
        c = by_id.get(s["conn_id"])
        if not c:
            continue
        tgt = s["target"]
        nid = int(tgt[5:]) if tgt.startswith("node:") else None
        c["mounts"].append({"target": tgt, "node_id": nid,
                            "label": node_names.get(nid) if nid else None,
                            "state": s["state"], "code": s["code"], "detail": s["detail"],
                            "checked_at": s["checked_at"]})
    projects = [{"id": p["id"], "name": p["name"]} for p in db_get_projects() or []]
    pnames = {p["id"]: p["name"] for p in projects}
    # État de chaque accès sur les nœuds : le pire des nœuds (un dossier introuvable se voit).
    views = _views()
    for g in _grants():
        c = by_id.get(g["conn_id"])
        if not c:
            continue
        src = "%d/%s" % (g["conn_id"], g["path"]) if g["path"] else str(g["conn_id"])
        scope = _scope_for_project(g["project_id"])
        entry = next((e for e, s in (views.get(scope) or {}).items() if s == src), None)
        problems = []
        for tgt, vs in _view_state.items():
            st = vs.get("%s/%s" % (scope, entry)) if entry else None
            if st and st.get("state") != "mounted":
                nid = int(tgt[5:])
                problems.append({"node": node_names.get(nid), "code": st.get("code")})
        c["grants"].append({"id": g["id"], "path": g["path"], "project_id": g["project_id"],
                            "project": pnames.get(g["project_id"]), "label": g.get("label") or "",
                            "display": _grant_label(g, by_id),
                            "container_path": CONTAINER_MOUNT + "/" + entry if entry else None,
                            "problems": problems})
    return {"volumes": _volumes(), "connections": conns, "projects": projects,
            "hosts": {k: v for k, v in _extra.items()}}


# ─── Manifeste ────────────────────────────────────────────────────────────────
__manifest__ = {
    "id":            "storage",
    "label":         "Stockage",
    "nav_tab":       "storage",
    "tab_template":  "storage/settings_tab.html",
    "settings_keys": {},
}


def register_routes(bp):
    from flask import request, jsonify
    from app.auth import require_perm, current_user

    def _body_connection(d, existing=None):
        c = dict(existing or {})
        for k in ("name", "type", "server", "share", "options", "username", "domain"):
            if k in d:
                c[k] = (d.get(k) or "").strip()
        if d.get("password"):                     # vide = on garde le secret enregistré
            c["secret"] = d["password"]
        if d.get("clear_password"):
            c["secret"] = ""
        if c.get("type") not in _TYPES:
            raise ValueError("type")
        c["server"] = (c.get("server") or "").strip().strip("/\\")
        c["share"] = (c.get("share") or "").strip().replace("\\", "/").strip("/") \
            if c["type"] == "cifs" else "/" + (c.get("share") or "").strip().strip("/")
        if not c.get("name") or not c["server"] or not c["share"].strip("/"):
            raise ValueError("required")
        if re.search(r"[\s,]", c["server"]):
            raise ValueError("server")
        return c

    @bp.route("/api/storage/overview", methods=["GET"])
    @require_perm("settings.edit")
    def storage_overview():
        return jsonify(overview())

    @bp.route("/api/storage/connections", methods=["POST"])
    @require_perm("settings.edit")
    def storage_conn_create():
        from app.database import get_db
        try:
            c = _body_connection(request.json or {})
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        _ensure_tables()
        with get_db() as db:
            cur = db.execute("INSERT INTO storage_connections (name,type,server,share,options,username,"
                             "domain,secret,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                             (c["name"], c["type"], c["server"], c["share"], c.get("options") or None,
                              c.get("username") or None, c.get("domain") or None,
                              c.get("secret") or None, _now()))
            db.commit()
        kick()
        return jsonify({"ok": True, "id": cur.lastrowid})

    @bp.route("/api/storage/connections/<int:cid>", methods=["PATCH", "DELETE"])
    @require_perm("settings.edit")
    def storage_conn_edit(cid):
        from app.database import get_db
        cur = _connection(cid, with_secret=True)
        if not cur:
            return jsonify({"error": "unknown"}), 404
        if request.method == "DELETE":
            with get_db() as db:
                db.execute("DELETE FROM storage_grants WHERE conn_id=?", (cid,))
                db.execute("DELETE FROM storage_connections WHERE id=?", (cid,))
                db.commit()
            kick()
            return jsonify({"ok": True})
        try:
            c = _body_connection(request.json or {}, cur)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        with get_db() as db:
            db.execute("UPDATE storage_connections SET name=?,type=?,server=?,share=?,options=?,"
                       "username=?,domain=?,secret=? WHERE id=?",
                       (c["name"], c["type"], c["server"], c["share"], c.get("options") or None,
                        c.get("username") or None, c.get("domain") or None, c.get("secret") or None, cid))
            db.commit()
        kick()
        return jsonify({"ok": True})

    @bp.route("/api/storage/test", methods=["POST"])
    @require_perm("settings.edit")
    def storage_test():
        d = request.json or {}
        existing = _connection(int(d["id"]), with_secret=True) if d.get("id") else None
        try:
            c = _body_connection(dict(d, name=d.get("name") or "test"), existing)
        except ValueError as e:
            return jsonify({"ok": False, "code": "invalid", "detail": str(e)}), 400
        return jsonify(test_connection(c))

    @bp.route("/api/storage/connections/<int:cid>/browse", methods=["GET"])
    @require_perm("settings.edit")
    def storage_conn_browse(cid):
        if not _connection(cid):
            return jsonify({"error": "unknown"}), 404
        if not _orch_mounted(cid):
            return jsonify({"error": "not_mounted"}), 409
        try:
            _b, full = _orch_path(cid, request.args.get("path") or "")
            return jsonify({"path": _clean_rel(request.args.get("path") or ""),
                            "items": _list_dir(full, dirs_only=True)})
        except (ValueError, OSError) as e:
            return jsonify({"error": str(e)}), 400

    @bp.route("/api/storage/grants", methods=["POST"])
    @require_perm("settings.edit")
    def storage_grant_create():
        from app.database import get_db, db_get_project
        d = request.json or {}
        cid = d.get("conn_id")
        if not _connection(cid if isinstance(cid, int) else -1):
            return jsonify({"error": "unknown"}), 404
        try:
            path = _clean_rel(d.get("path"))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        pid = d.get("project_id")
        if pid is not None and not db_get_project(pid):
            return jsonify({"error": "project"}), 400
        with get_db() as db:
            dup = db.execute("SELECT id FROM storage_grants WHERE conn_id=? AND path=? AND "
                             "project_id IS ?", (cid, path, pid)).fetchone()
            if dup:
                return jsonify({"error": "duplicate"}), 409
            cur = db.execute("INSERT INTO storage_grants (conn_id,path,project_id,label,created_at) "
                             "VALUES (?,?,?,?,?)", (cid, path, pid, (d.get("label") or "").strip() or None, _now()))
            db.commit()
        kick()
        return jsonify({"ok": True, "id": cur.lastrowid})

    @bp.route("/api/storage/grants/<int:gid>", methods=["PATCH", "DELETE"])
    @require_perm("settings.edit")
    def storage_grant_edit(gid):
        from app.database import get_db
        with get_db() as db:
            if request.method == "DELETE":
                db.execute("DELETE FROM storage_grants WHERE id=?", (gid,))
            else:
                db.execute("UPDATE storage_grants SET label=? WHERE id=?",
                           ((request.json or {}).get("label", "").strip() or None, gid))
            db.commit()
        kick()
        return jsonify({"ok": True})

    @bp.route("/api/storage/install-tools", methods=["POST"])
    @require_perm("settings.edit")
    def storage_install_tools():
        """Installe cifs-utils + nfs-common sur l'orchestrateur ou sur un nœud — geste EXPLICITE
        proposé là où un montage échoue sur « outils absents » (installation antérieure à leur
        ajout dans les installeurs). `apt-get update` d'abord : un index périmé rend des 404."""
        from app.database import db_get_node
        from app import node_driver
        target = str((request.json or {}).get("target") or "")
        cmd = ("export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && "
               "apt-get install -y -qq --no-install-recommends cifs-utils nfs-common")
        if target == "orch":
            try:
                r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=900)
                ok, out = r.returncode == 0, (r.stderr or r.stdout or "")
            except Exception as e:
                ok, out = False, str(e)
        elif target.startswith("node:") and target[5:].isdigit():
            node = db_get_node(int(target[5:]))
            if not node:
                return jsonify({"ok": False, "error": "unknown"}), 404
            rc, o, e = node_driver.host_exec(node, cmd, timeout=900)
            ok, out = rc == 0, (e or o or "")
        else:
            return jsonify({"ok": False, "error": "target"}), 400
        if ok:
            kick()
        return jsonify({"ok": ok, "detail": out[-400:]}), (200 if ok else 500)

    @bp.route("/api/storage/refresh", methods=["POST"])
    @require_perm("settings.edit")
    def storage_refresh():
        kick()
        return jsonify({"ok": True})

    # ── Accès utilisateur : les dossiers que JE peux parcourir ──
    @bp.route("/api/storage/folders", methods=["GET"])
    @require_perm("media.manage")
    def storage_folders():
        return jsonify({"folders": visible_folders(current_user(),
                                                   request.args.get("project_id", type=int))})

    @bp.route("/api/storage/folders/<int:gid>/list", methods=["GET"])
    @require_perm("media.manage")
    def storage_folder_list(gid):
        try:
            g, full = folder_path(current_user(), gid, request.args.get("path") or "",
                                  request.args.get("project_id", type=int))
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        if not g["mounted"]:
            return jsonify({"error": "not_mounted"}), 409
        try:
            return jsonify({"path": _clean_rel(request.args.get("path") or ""), "items": _list_dir(full)})
        except OSError as e:
            return jsonify({"error": str(e)}), 400
