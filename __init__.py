# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Core plugin storage : gestion du volume média partagé (filebrowser LXC).

Pattern identique à webrtc_gateway : un LXC dédié géré depuis Settings → Stockage,
plutôt que depuis la palette plugins."""
import logging
import threading

from app import settings as st
from app.database import db_set_setting, db_get_container

log = logging.getLogger(__name__)

PLUGIN_VERSION = "0.2.0"


import os as _os
_SCRIPT_PATH = _os.path.join(_os.path.dirname(__file__), "lxc_script.py")


def _render_script(params: dict, hostname: str) -> str:
    with open(_SCRIPT_PATH) as _f:
        _template = _f.read()
    return _template.format(
        config=repr(params),
        hostname=hostname,
        plugin_version=PLUGIN_VERSION,
    )

def _storage_params():
    return {
        "media_dir":           st.get("storage_media_dir") or "/mnt/media",
        "http_port":           int(st.get("storage_http_port") or 8090),
        "filebrowser_version": st.get("storage_filebrowser_version") or "2.31.2",
        "username":            st.get("storage_username") or "admin",
        "password":            st.get("storage_password") or "",
    }


def status():
    vmid     = int(st.get("storage_vmid") or 0)
    ip       = st.get("storage_ip") or ""
    running  = False
    hostname = None
    proxmox_status = None

    if vmid:
        c = db_get_container(vmid)
        if c:
            hostname       = c.get("hostname")
            proxmox_status = c.get("status")
            running        = proxmox_status == "running"

    # ★ « ACTIVÉ » = LE CONTENEUR EST DÉPLOYÉ. Ce service n'a pas d'interrupteur :
    # on l'active en le déployant. Sans cette clé, la page ne pouvait rien dire et
    # affichait « — », qu'il soit déployé ou pas.
    return {
        "enabled": bool(vmid),
        "vmid":           vmid or None,
        "ip":             ip or None,
        "hostname":       hostname,
        "proxmox_status": proxmox_status,
        "running":        running,
        "media_dir":      st.get("storage_media_dir") or "/mnt/media",
        "http_port":      int(st.get("storage_http_port") or 8090),
        "username":       st.get("storage_username") or "admin",
        "filebrowser_url": f"http://{ip}:{st.get('storage_http_port') or 8090}" if ip else None,
    }


def deploy_storage_iter(vmid=None):
    """Déploie le container storage (generator de lignes de progression)."""
    from app.containers import creer_container
    from app.projects import _attendre_ip, _attendre_agent
    from app.deploy import deployer_script
    from app.allocations import get_free_vmid

    target_vmid = int(vmid) if vmid else None
    if not target_vmid:
        target_vmid = get_free_vmid()
    if not target_vmid:
        yield "❌ Aucun VMID disponible"
        return

    hostname = f"storage-{target_vmid}"
    yield f"📦 Création du container storage (VMID {target_vmid})…"
    created = creer_container(
        vmid=target_vmid,
        hostname=hostname,
        media_bind=True,
        media_host_dir=st.get("storage_media_dir") or "/mnt/media",
    )
    if not created:
        yield "❌ Échec création container"
        return

    yield "⏳ Attente de l'IP…"
    ip = _attendre_ip(created)
    if not ip:
        yield "❌ IP non obtenue"
        return

    yield "⏳ Attente de l'agent…"
    if not _attendre_agent(ip):
        yield "❌ Agent injoignable"
        return

    params = _storage_params()
    params["plugin_version"] = PLUGIN_VERSION
    content = _render_script(params, hostname)
    yield "🚀 Déploiement du script filebrowser…"
    ok = deployer_script(created, "storage", params, script_content=content)
    if not ok:
        yield "❌ Déploiement échoué"
        return

    db_set_setting("storage_vmid", created)
    db_set_setting("storage_ip", ip)
    yield f"✅ Passerelle stockage déployée (VMID {created}, IP {ip})"


def deploy_storage(vmid=None):
    for line in deploy_storage_iter(vmid):
        pass


def destroy_storage():
    vmid = int(st.get("storage_vmid") or 0)
    st.set("storage_vmid", 0)
    st.set("storage_ip", "")
    if not vmid:
        return True, "Aucun container stockage à détruire"
    if not db_get_container(vmid):
        return True, f"container #{vmid} déjà absent — settings réinitialisés"
    from app.containers import detruire_container
    detruire_container(vmid)
    return True, f"container #{vmid} détruit"


# ─── Core plugin manifest ─────────────────────────────────────────────

__manifest__ = {
    "id":            "storage",
    "label":         "Stockage",
    "nav_tab":       "storage",
    "tab_template":  "settings_tabs/storage.html",
    "settings_keys": {
        "storage_vmid":               {"type": "int",  "default": 0},
        "storage_ip":                 {"type": "str",  "default": ""},
        "storage_media_dir":          {"type": "str",  "default": "/mnt/media"},
        "storage_http_port":          {"type": "int",  "default": 8090},
        "storage_username":           {"type": "str",  "default": "admin"},
        "storage_password":           {"type": "str",  "default": ""},
        "storage_filebrowser_version":{"type": "str",  "default": "2.31.2"},
    },
}


def register_routes(bp):
    from flask import request, jsonify, Response, stream_with_context
    from app.auth import require_login, require_perm

    @bp.route("/api/storage/status", methods=["GET"])
    @require_login
    def storage_status():
        return jsonify(status())

    @bp.route("/api/storage/deploy", methods=["POST"])
    @require_perm("settings.edit")
    def storage_deploy():
        body = request.get_json(force=True, silent=True) or {}
        vmid = body.get("vmid")
        def gen():
            try:
                for line in deploy_storage_iter(vmid):
                    yield line + "\n"
            except Exception as e:
                yield f"❌ Erreur inattendue : {e}\n"
        return Response(stream_with_context(gen()),
                        mimetype="text/plain; charset=utf-8",
                        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})

    @bp.route("/api/storage/destroy", methods=["POST"])
    @require_perm("settings.edit")
    def storage_destroy():
        def _run():
            ok, msg = destroy_storage()
            from app.database import db_add_alert
            db_add_alert(f"Stockage : {msg}", "info" if ok else "warning", kind="disk")
        threading.Thread(target=_run, daemon=True).start()
        return jsonify({"status": "suppression_en_cours"})

    @bp.route("/api/storage/apply", methods=["POST"])
    @require_perm("settings.edit")
    def storage_apply():
        from app.database import db_set_setting
        data = request.json or {}
        for k in ("media_dir", "username", "password", "filebrowser_version"):
            if k in data:
                db_set_setting(f"storage_{k}", str(data[k]))
        for k in ("http_port",):
            if k in data:
                try:
                    db_set_setting(f"storage_{k}", int(data[k]))
                except (TypeError, ValueError):
                    return jsonify({"ok": False, "error": f"{k} doit être un entier"}), 400
        return jsonify({"ok": True})
