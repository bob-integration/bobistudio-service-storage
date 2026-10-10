# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.
"""Réconciliation des montages réseau (SMB/NFS) — exécuté TEL QUEL sur l'hôte cible.

Ce fichier n'est PAS importé par l'orchestrateur : son texte est passé à `python3 -c` sur un
nœud (via l'agent-nœud) ou sur l'orchestrateur lui-même. L'état VOULU arrive en JSON sur
l'entrée standard — c'est là, et seulement là, que voyagent les identifiants : jamais dans
la ligne de commande, donc jamais dans `ps`.

Entrée : {"base": "/srv/bobi-ext", "cred_dir": "/etc/bobi/storage",
          "conns": [{"id": 3, "type": "cifs"|"nfs", "remote": "//srv/share",
                     "options": "vers=3.0", "cred": {"username","password","domain"} | null}],
          "views": {"p12": {"Archives-Rushs": "3/Rushs/Projet A"}, "all": {...}}}
Sortie (stdout, une ligne JSON) :
          {"conns": {"3": {"state": "mounted"|"error", "code", "detail"}},
           "views": {"p12/Archives-Rushs": {"state", "code", "detail"}},
           "tools": {"cifs": bool, "nfs": bool}, "propagation": "shared"|...}

Disposition sur l'hôte : <base>/conn/<id> = la connexion montée EN LECTURE SEULE ;
<base>/views/<portée>/<entrée> = un bind du dossier accordé. Un conteneur reçoit
<base>/views/<portée> en `ro,rslave` : ajouter ou retirer un bind ici apparaît/disparaît
dans le conteneur déjà démarré, sans le recréer.

Idempotent : relancer avec le même état ne touche à rien. Ne démonte que sous <base>.
"""
import json, os, shutil, subprocess, sys

ERR_CODES = (
    ("permission denied", "auth"), ("error(13)", "auth"), ("access denied", "auth"),
    ("logon failure", "auth"),
    ("no such file", "not_found"), ("error(2)", "not_found"), ("bad network name", "not_found"),
    ("host is down", "unreachable"), ("no route to host", "unreachable"),
    ("could not resolve", "unreachable"), ("connection timed out", "unreachable"),
    ("connection refused", "unreachable"), ("error(112)", "unreachable"), ("error(113)", "unreachable"),
    ("operation not supported", "protocol"), ("error(95)", "protocol"),
    ("unknown filesystem type", "tools"), ("wrong fs type", "tools"),
)


def run(argv, timeout=40):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except FileNotFoundError as e:
        return 127, str(e)


def classify(text):
    low = (text or "").lower()
    for needle, code in ERR_CODES:
        if needle in low:
            return code
    return "other"


def mounts_under(base):
    """{target: source} des montages SOUS base (lu dans /proc/self/mountinfo)."""
    out = {}
    try:
        with open("/proc/self/mountinfo") as f:
            for line in f:
                parts = line.split()
                tgt = parts[4].replace("\\040", " ")
                if tgt.startswith(base + "/"):
                    sep = parts.index("-")
                    out[tgt] = parts[sep + 2].replace("\\040", " ")
    except OSError:
        pass
    return out


def propagation(path):
    rc, out = run(["findmnt", "-n", "-o", "PROPAGATION", "--target", path], timeout=10)
    return out.strip() if rc == 0 else "unknown"


def write_cred(path, cred):
    body = "username=%s\npassword=%s\n" % (cred.get("username") or "", cred.get("password") or "")
    if cred.get("domain"):
        body += "domain=%s\n" % cred["domain"]
    try:
        with open(path) as f:
            if f.read() == body:
                return
    except OSError:
        pass
    old = os.umask(0o077)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        os.umask(old)


def umount(target):
    rc, out = run(["umount", target], timeout=20)
    if rc != 0:
        rc, out = run(["umount", "-l", target], timeout=20)
    return rc == 0


def main():
    want = json.loads(sys.stdin.read() or "{}")
    base = want["base"].rstrip("/")
    cred_dir = want.get("cred_dir") or "/etc/bobi/storage"
    conn_dir, view_dir = base + "/conn", base + "/views"
    res = {"conns": {}, "views": {},
           "tools": {"cifs": bool(shutil.which("mount.cifs")), "nfs": bool(shutil.which("mount.nfs"))}}
    for d in (conn_dir, view_dir):
        os.makedirs(d, exist_ok=True)
    old = os.umask(0o077)
    os.makedirs(cred_dir, exist_ok=True)
    os.umask(old)
    os.chmod(cred_dir, 0o700)

    conns = {str(c["id"]): c for c in want.get("conns") or []}
    views = want.get("views") or {}
    current = mounts_under(base)

    # 1) Vues en trop d'abord (elles reposent sur les connexions) — les plus profondes en premier.
    wanted_views = {"%s/%s/%s" % (view_dir, scope, entry)
                    for scope, entries in views.items() for entry in entries}
    for tgt in sorted((t for t in current if t.startswith(view_dir + "/")), key=len, reverse=True):
        if tgt not in wanted_views:
            umount(tgt)

    # 2) Connexions retirées : démonter, effacer l'identifiant.
    for tgt in list(current):
        if tgt.startswith(conn_dir + "/"):
            cid = tgt[len(conn_dir) + 1:].split("/")[0]
            if cid not in conns:
                umount(tgt)
    for name in os.listdir(cred_dir):
        if name.endswith(".cred") and name[:-5] not in conns:
            try:
                os.remove(os.path.join(cred_dir, name))
            except OSError:
                pass

    # 3) Connexions voulues : monter (lecture seule, TOUJOURS).
    current = mounts_under(base)
    for cid, c in conns.items():
        tgt = "%s/%s" % (conn_dir, cid)
        os.makedirs(tgt, exist_ok=True)
        if tgt in current:
            if current[tgt] == c["remote"]:
                rc, out = run(["ls", "-1", tgt], timeout=15)    # monté mais mort (serveur parti) ?
                res["conns"][cid] = ({"state": "mounted"} if rc == 0 else
                                     {"state": "error", "code": classify(out) if rc != 124 else "unreachable",
                                      "detail": out[-300:]})
                continue
            umount(tgt)                                         # cible changée → remonter
        opts = ["ro"]
        if c["type"] == "cifs":
            if not res["tools"]["cifs"]:
                res["conns"][cid] = {"state": "error", "code": "tools", "detail": "mount.cifs absent (cifs-utils)"}
                continue
            if c.get("cred"):
                cpath = os.path.join(cred_dir, cid + ".cred")
                write_cred(cpath, c["cred"])
                opts.append("credentials=" + cpath)
            else:
                opts.append("guest")
            opts += ["uid=0", "gid=0", "file_mode=0444", "dir_mode=0555"]
        elif not res["tools"]["nfs"]:
            res["conns"][cid] = {"state": "error", "code": "tools", "detail": "mount.nfs absent (nfs-common)"}
            continue
        if c.get("options"):
            opts += [o for o in c["options"].split(",") if o.strip() and o.strip() not in ("rw",)]
        rc, out = run(["mount", "-t", c["type"], c["remote"], tgt, "-o", ",".join(opts)])
        res["conns"][cid] = ({"state": "mounted"} if rc == 0 else
                             {"state": "error", "code": classify(out), "detail": out[-300:]})

    # 4) Vues voulues : bind du dossier accordé. Le dossier SOURCE d'un bind ne se relit pas de
    #    façon fiable dans mountinfo (on n'y voit que le périphérique) : on tient donc à côté la
    #    table entrée → source posée au dernier passage, pour rebinder une entrée dont l'accès a
    #    changé de dossier sans changer de nom.
    state_path = view_dir + "/.sources.json"
    try:
        with open(state_path) as f:
            prev_src = json.load(f)
    except (OSError, ValueError):
        prev_src = {}
    current = mounts_under(base)
    for scope, entries in views.items():
        for entry, src_rel in entries.items():
            key = "%s/%s" % (scope, entry)
            tgt = "%s/%s" % (view_dir, key)
            if tgt in current and prev_src.get(key) != src_rel:
                umount(tgt)
    current = mounts_under(base)
    for scope, entries in views.items():
        for entry, src_rel in entries.items():
            key = "%s/%s" % (scope, entry)
            tgt = "%s/%s" % (view_dir, key)
            cid = src_rel.split("/")[0]
            if (res["conns"].get(cid) or {}).get("state") != "mounted":
                res["views"][key] = {"state": "error", "code": "conn_down"}
                continue
            src = os.path.realpath("%s/%s" % (conn_dir, src_rel))
            if not (src == conn_dir + "/" + cid or src.startswith(conn_dir + "/" + cid + "/")):
                res["views"][key] = {"state": "error", "code": "outside"}
                continue
            if not os.path.isdir(src):
                res["views"][key] = {"state": "error", "code": "folder_missing"}
                continue
            if tgt in current:
                res["views"][key] = {"state": "mounted"}
                continue
            os.makedirs(tgt, exist_ok=True)
            rc, out = run(["mount", "--bind", src, tgt])
            if rc == 0:
                run(["mount", "-o", "remount,bind,ro", tgt])
            res["views"][key] = ({"state": "mounted"} if rc == 0 else
                                 {"state": "error", "code": classify(out), "detail": out[-300:]})

    # 5) Ménage des dossiers vides laissés par des vues/portées retirées (jamais un montage).
    #    Deux niveaux seulement (<portée>/<entrée>) : ne JAMAIS descendre dans un bind — ce serait
    #    parcourir le partage entier.
    current = mounts_under(base)
    for scope in os.listdir(view_dir):
        sp = os.path.join(view_dir, scope)
        if not os.path.isdir(sp) or sp in current:
            continue
        for entry in os.listdir(sp):
            ep = os.path.join(sp, entry)
            if ep not in current and os.path.isdir(ep) and not os.listdir(ep):
                try:
                    os.rmdir(ep)
                except OSError:
                    pass
        if scope not in views and not os.listdir(sp):
            try:
                os.rmdir(sp)
            except OSError:
                pass
    for scope in views:
        os.makedirs("%s/%s" % (view_dir, scope), exist_ok=True)
    try:
        with open(state_path + ".tmp", "w") as f:
            json.dump({"%s/%s" % (s, e): src for s, ents in views.items() for e, src in ents.items()}, f)
        os.replace(state_path + ".tmp", state_path)
    except OSError:
        pass

    res["propagation"] = propagation(view_dir)
    print(json.dumps(res))


main()
