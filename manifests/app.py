#!/usr/bin/env python3
"""LAN Minecraft admin — RCON + /data + scale do Deployment do jogo."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import struct
import tarfile
import zipfile
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)

DATA = Path(os.environ.get("MC_DATA", "/data"))
BACKUPS = DATA / "backups"
NS = os.environ.get("POD_NAMESPACE", "default")
DEPLOY = os.environ.get("MC_DEPLOYMENT", "minecraft")
RCON_HOST = os.environ.get("RCON_HOST", "minecraft")
RCON_PORT = int(os.environ.get("RCON_PORT", "25575"))
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET") or secrets.token_hex(16)
# mundos zip ~1Gi+; 413 era o teto antigo de 512MiB
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024 * 1024
app.config["MAX_FORM_MEMORY_SIZE"] = 2 * 1024 * 1024

SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

HTML = """
<!doctype html>
<html lang="pt-BR">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Minecraft admin</title>
<style>
:root{--bg:#0f1419;--card:#1a2330;--fg:#e7ecf3;--mut:#8b9bb4;--acc:#3dd68c;--bad:#ff6b6b;--line:#2a3545}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;justify-content:space-between;align-items:center;padding:14px 20px;border-bottom:1px solid var(--line)}
a{color:var(--acc)} main{max-width:1100px;margin:0 auto;padding:20px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
h2{margin:0 0 10px;font-size:16px} .mut{color:var(--mut);font-size:13px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input,select,textarea,button{background:#0d1218;color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
button{background:#1f6f4a;border:0;cursor:pointer;font-weight:600}
button.bad{background:#7a2d2d} button:disabled{opacity:.45;cursor:default}
.badge{background:#1f6f4a;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700}
.flash{background:#2a3a18;padding:8px 12px;border-radius:8px}
table{width:100%;border-collapse:collapse} td,th{text-align:left;padding:6px 4px;border-bottom:1px solid var(--line);font-size:13px}
pre{white-space:pre-wrap;background:#0d1218;padding:10px;border-radius:8px;max-height:240px;overflow:auto}
progress{width:100%;height:14px;accent-color:#3dd68c}
#import-status{min-height:1.2em}
</style>
<header>
  <strong>Minecraft · L7</strong>
  {% if user %}<span class="mut">{{ user }} · {{ status }}</span><a href="{{ url_for('logout') }}">sair</a>{% endif %}
</header>
<main>
{% for m in flashes %}<div class="flash">{{ m }}</div>{% endfor %}
{% if not user %}
<section class="card">
  <h2>Login</h2>
  <form method="post" action="{{ url_for('login') }}" class="row">
    <input name="username" placeholder="user" autocomplete="username">
    <input name="password" type="password" placeholder="senha" autocomplete="current-password">
    <button>Entrar</button>
  </form>
</section>
{% else %}
<section class="card">
  <h2>Servidor</h2>
  <p class="mut">jogo {{ deploy }} · replicas={{ replicas }} · rcon {{ rcon_ok }} · disco {{ disk }}</p>
  <form method="post" action="{{ url_for('power') }}" class="row">
    <button name="action" value="on">Ligar</button>
    <button class="bad" name="action" value="off">Desligar</button>
    <button name="action" value="restart">Restart</button>
  </form>
</section>
<section class="card">
  <h2>Console RCON</h2>
  <form method="post" action="{{ url_for('rcon') }}" class="row">
    <input name="cmd" placeholder="say olá" style="flex:1" value="list">
    <button>Enviar</button>
  </form>
  {% if rcon_out %}<pre>{{ rcon_out }}</pre>{% endif %}
</section>
<section class="card">
  <h2>Mundos</h2>
  <p class="mut">Só um mundo ativo. Criar/importar só entra na lista — o servidor só troca quando você clica Ativar.</p>
  <table>
    <tr><th>mundo</th><th>tamanho</th><th>estado</th><th></th></tr>
    {% for w in worlds %}
    <tr>
      <td><strong>{{ w.name }}</strong></td>
      <td>{{ w.size }}</td>
      <td>{% if w.active %}<span class="badge">ATIVO</span>{% else %}<span class="mut">inativo</span>{% endif %}</td>
      <td>
        <form method="post" action="{{ url_for('world_act') }}" class="row">
          <input type="hidden" name="world" value="{{ w.name }}">
          {% if w.active %}
          <button disabled>ativo</button>
          {% else %}
          <button name="action" value="activate">Ativar</button>
          <button class="bad" name="action" value="delete" onclick="return confirm('Apagar o mundo {{ w.name }}? Irreversível.')">apagar</button>
          {% endif %}
          <button name="action" value="backup">bkp</button>
        </form>
      </td>
    </tr>
    {% endfor %}
  </table>
  <form method="post" action="{{ url_for('world_new') }}" class="row" style="margin-top:10px">
    <input name="name" placeholder="nome-do-mundo" required>
    <button>Criar mundo</button>
  </form>
  <form id="import-form" method="post" action="{{ url_for('world_import') }}" enctype="multipart/form-data" class="row" style="margin-top:8px">
    <input name="name" placeholder="nome ao importar" required>
    <input type="file" name="file" accept=".zip,.tgz,.tar.gz" required>
    <button id="import-btn" type="submit">Importar zip/tgz (lista, não ativa)</button>
  </form>
  <div style="margin-top:10px">
    <progress id="import-bar" max="100" value="0" aria-label="upload do mundo"></progress>
    <p id="import-status" class="mut">Arquivo até ~8 GiB. A barra mede o upload; depois extrai no disco.</p>
  </div>
</section>
<script>
(function(){
  const form = document.getElementById('import-form');
  if (!form) return;
  const bar = document.getElementById('import-bar');
  const st = document.getElementById('import-status');
  const btn = document.getElementById('import-btn');
  form.addEventListener('submit', function(ev){
    ev.preventDefault();
    const fd = new FormData(form);
    const file = fd.get('file');
    if (!file || !file.size) { st.textContent = 'escolha um arquivo'; return; }
    const xhr = new XMLHttpRequest();
    xhr.open('POST', form.action);
    xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
    xhr.setRequestHeader('Accept', 'application/json');
    btn.disabled = true;
    bar.value = 0;
    const total = file.size;
    const fmt = n => n > 1073741824 ? (n/1073741824).toFixed(2)+' GiB' : (n/1048576).toFixed(1)+' MiB';
    st.textContent = 'enviando 0 / ' + fmt(total);
    xhr.upload.onprogress = function(e){
      const loaded = e.lengthComputable ? e.loaded : 0;
      const max = e.lengthComputable ? e.total : total;
      bar.max = 100;
      bar.value = max ? Math.min(100, Math.round(loaded * 100 / max)) : 0;
      st.textContent = 'enviando ' + fmt(loaded) + ' / ' + fmt(max) + ' (' + bar.value + '%)';
    };
    xhr.onload = function(){
      btn.disabled = false;
      let msg = xhr.responseText || ('HTTP ' + xhr.status);
      try {
        const j = JSON.parse(xhr.responseText);
        msg = j.msg || msg;
        if (j.ok) { bar.value = 100; st.textContent = msg; location.reload(); return; }
      } catch (e) {}
      if (xhr.status === 413) msg = 'arquivo maior que o teto do servidor (8 GiB)';
      st.textContent = 'falhou (' + xhr.status + '): ' + msg.slice(0, 240);
    };
    xhr.onerror = function(){
      btn.disabled = false;
      st.textContent = 'rede falhou no meio do upload';
    };
    xhr.onreadystatechange = function(){
      if (xhr.readyState === 4) return;
      if (xhr.readyState >= 2 && bar.value >= 99) st.textContent = 'upload ok, extraindo no disco…';
    };
    xhr.send(fd);
  });
})();
</script>
<section class="card">
  <h2>Versão e tipo</h2>
  <p class="mut">itzg · TYPE={{ server_type }} · VERSION={{ server_version }}. Troca desliga o jogo, aplica env e liga de novo. Mundo ativo não muda.</p>
  <form method="post" action="{{ url_for('server_apply') }}" class="row">
    <select name="type">
      {% for t in server_types %}
      <option value="{{ t }}" {% if t==server_type %}selected{% endif %}>{{ t }}</option>
      {% endfor %}
    </select>
    <input name="version" value="{{ server_version }}" placeholder="LATEST ou 1.21.4" required>
    <button>Aplicar tipo/versão</button>
  </form>
</section>
<section class="card">
  <h2>{{ jar_label }}</h2>
  <p class="mut">{{ jar_hint }} Pasta <code>{{ jar_dir }}</code>. Só .jar. Vanilla não usa isso.</p>
  <table>
    {% for j in jars %}
    <tr>
      <td>{{ j.name }}</td><td>{{ j.size }}</td>
      <td>
        <form method="post" action="{{ url_for('jar_act') }}" class="row">
          <input type="hidden" name="name" value="{{ j.name }}">
          <button class="bad" name="action" value="delete" onclick="return confirm('Remover {{ j.name }}?')">apagar</button>
        </form>
      </td>
    </tr>
    {% else %}
    <tr><td colspan="3" class="mut">nenhum jar</td></tr>
    {% endfor %}
  </table>
  <form id="jar-form" method="post" action="{{ url_for('jar_upload') }}" enctype="multipart/form-data" class="row" style="margin-top:8px">
    <input type="file" name="file" accept=".jar" required {% if not jar_enabled %}disabled{% endif %}>
    <button id="jar-btn" type="submit" {% if not jar_enabled %}disabled{% endif %}>Enviar jar</button>
  </form>
  <div style="margin-top:10px">
    <progress id="jar-bar" max="100" value="0"></progress>
    <p id="jar-status" class="mut">Upload com barra. Depois restart do jogo pra carregar.</p>
  </div>
</section>
<script>
(function(){
  const form = document.getElementById('jar-form');
  if (!form) return;
  const bar = document.getElementById('jar-bar');
  const st = document.getElementById('jar-status');
  const btn = document.getElementById('jar-btn');
  form.addEventListener('submit', function(ev){
    ev.preventDefault();
    const fd = new FormData(form);
    const file = fd.get('file');
    if (!file || !file.size) { st.textContent = 'escolha um .jar'; return; }
    const xhr = new XMLHttpRequest();
    xhr.open('POST', form.action);
    xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
    xhr.setRequestHeader('Accept', 'application/json');
    btn.disabled = true; bar.value = 0;
    const fmt = n => (n/1048576).toFixed(1)+' MiB';
    xhr.upload.onprogress = function(e){
      const max = e.lengthComputable ? e.total : file.size;
      bar.value = max ? Math.min(100, Math.round(e.loaded * 100 / max)) : 0;
      st.textContent = 'enviando ' + fmt(e.loaded) + ' / ' + fmt(max);
    };
    xhr.onload = function(){
      btn.disabled = false;
      let msg = xhr.responseText || ('HTTP '+xhr.status);
      try { const j = JSON.parse(xhr.responseText); msg = j.msg || msg; if (j.ok) { location.reload(); return; } } catch (e) {}
      st.textContent = 'falhou ('+xhr.status+'): '+String(msg).slice(0,240);
    };
    xhr.onerror = function(){ btn.disabled = false; st.textContent = 'rede falhou'; };
    xhr.send(fd);
  });
})();
</script>
<section class="card">
  <h2>Backups em /data/backups</h2>
  <table>
    {% for b in backups %}
    <tr>
      <td>{{ b.name }}</td><td>{{ b.size }}</td>
      <td>
        <form method="post" action="{{ url_for('backup_act') }}" class="row">
          <input type="hidden" name="name" value="{{ b.name }}">
          <button name="action" value="restore">restore (para o level ativo)</button>
          <button class="bad" name="action" value="delete">apagar</button>
        </form>
      </td>
    </tr>
    {% endfor %}
  </table>
</section>
<section class="card">
  <h2>Users (ops / whitelist / ban)</h2>
  <form method="post" action="{{ url_for('user_act') }}" class="row">
    <input name="player" placeholder="nick">
    <select name="action">
      <option value="op">op</option>
      <option value="deop">deop</option>
      <option value="whitelist_add">whitelist add</option>
      <option value="whitelist_remove">whitelist remove</option>
      <option value="kick">kick</option>
      <option value="ban">ban</option>
      <option value="pardon">pardon</option>
    </select>
    <button>Aplicar</button>
  </form>
  <pre>{{ users }}</pre>
</section>
{% endif %}
</main>
"""


def wants_json() -> bool:
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    acc = request.headers.get("Accept", "")
    return "application/json" in acc and "text/html" not in acc


def import_reply(ok: bool, msg: str, code: int = 200):
    if wants_json():
        return jsonify(ok=ok, msg=msg), (200 if ok else code)
    session["msg"] = msg
    return redirect(url_for("index"))


@app.errorhandler(413)
def too_large(_e):
    msg = "arquivo grande demais (teto 8 GiB)"
    if wants_json():
        return jsonify(ok=False, msg=msg), 413
    session["msg"] = msg
    return redirect(url_for("index")), 413


def flashes():
    return list(session.pop("_flashes", [])) if False else []


def login_required(fn):
    @wraps(fn)
    def wrap(*a, **k):
        if session.get("user") != ADMIN_USER:
            return redirect(url_for("index"))
        return fn(*a, **k)

    return wrap


def k8s(method: str, path: str, body: dict | None = None):
    token = (SA / "token").read_text()
    ca = SA / "ca.crt"
    ctx = __import__("ssl").create_default_context(cafile=str(ca))
    data = None if body is None else json.dumps(body).encode()
    req = urlrequest.Request(
        f"https://kubernetes.default.svc{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/strategic-merge-patch+json"
            if method == "PATCH"
            else "application/json",
        },
    )
    try:
        with urlrequest.urlopen(req, context=ctx, timeout=15) as resp:
            return json.loads(resp.read().decode() or "{}")
    except HTTPError as e:
        raise RuntimeError(e.read().decode()[:400]) from e
    except URLError as e:
        raise RuntimeError(str(e)) from e


SERVER_TYPES = (
    "VANILLA",
    "PAPER",
    "PURPUR",
    "SPIGOT",
    "FABRIC",
    "FORGE",
    "NEOFORGE",
    "QUILT",
)
MOD_TYPES = {"FABRIC", "FORGE", "NEOFORGE", "QUILT"}
PLUGIN_TYPES = {"PAPER", "PURPUR", "SPIGOT"}
SAFE_JAR = re.compile(r"^[A-Za-z0-9._+-]{1,180}\.jar$", re.I)
SAFE_VER = re.compile(r"^[A-Za-z0-9._+-]{1,32}$")


def deploy_obj() -> dict:
    return k8s("GET", f"/apis/apps/v1/namespaces/{NS}/deployments/{DEPLOY}")


def replicas() -> int:
    return int(deploy_obj().get("spec", {}).get("replicas") or 0)


def container_env() -> dict[str, str]:
    env = {}
    try:
        cs = deploy_obj().get("spec", {}).get("template", {}).get("spec", {}).get("containers") or []
        for c in cs:
            if c.get("name") == "minecraft":
                for e in c.get("env") or []:
                    if "name" in e and "value" in e:
                        env[e["name"]] = str(e["value"])
                break
    except Exception:
        pass
    return env


def patch_container_env(updates: dict[str, str]):
    k8s(
        "PATCH",
        f"/apis/apps/v1/namespaces/{NS}/deployments/{DEPLOY}",
        {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "minecraft",
                                "env": [{"name": k, "value": v} for k, v in updates.items()],
                            }
                        ]
                    }
                }
            }
        },
    )


def server_type() -> str:
    return (container_env().get("TYPE") or "VANILLA").upper()


def server_version() -> str:
    return container_env().get("VERSION") or "LATEST"


def jar_kind() -> tuple[str, Path, bool, str, str]:
    t = server_type()
    if t in MOD_TYPES:
        return (
            "mods",
            DATA / "mods",
            True,
            "Mods",
            "Fabric/Forge/NeoForge/Quilt leem /data/mods. Loader baixa na próxima subida.",
        )
    if t in PLUGIN_TYPES:
        return (
            "plugins",
            DATA / "plugins",
            True,
            "Plugins",
            "Paper/Purpur/Spigot leem /data/plugins.",
        )
    return (
        "mods",
        DATA / "mods",
        False,
        "Mods / plugins",
        "Mude TYPE para FABRIC/FORGE/PAPER etc. antes de mandar jar.",
    )


def list_jars():
    _kind, folder, _en, _lab, _hint = jar_kind()
    rows = []
    if folder.is_dir():
        for p in sorted(folder.iterdir()):
            if p.is_file() and p.suffix.lower() == ".jar":
                rows.append({"name": p.name, "size": dir_size(p)})
    return rows


def scale(n: int):
    k8s(
        "PATCH",
        f"/apis/apps/v1/namespaces/{NS}/deployments/{DEPLOY}",
        {"spec": {"replicas": n}},
    )


def parse_rcon_password() -> str:
    envp = os.environ.get("RCON_PASSWORD")
    if envp:
        return envp
    props = DATA / "server.properties"
    if props.exists():
        for line in props.read_text(errors="replace").splitlines():
            if line.startswith("rcon.password="):
                return line.split("=", 1)[1]
    yml = DATA / ".rcon-cli.yaml"
    if yml.exists():
        for line in yml.read_text(errors="replace").splitlines():
            if "password:" in line:
                return line.split(":", 1)[1].strip().strip("\"'")
    return ""


def rcon(cmd: str) -> str:
    pw = parse_rcon_password()
    if not pw:
        return "(sem senha rcon — servidor parado ou properties ausente)"
    s = socket.create_connection((RCON_HOST, RCON_PORT), timeout=8)

    def pkt(req_id: int, ptype: int, payload: str) -> bytes:
        body = struct.pack("<ii", req_id, ptype) + payload.encode("utf-8") + b"\x00\x00"
        return struct.pack("<i", len(body)) + body

    def read() -> tuple[int, str]:
        hdr = s.recv(4)
        if len(hdr) < 4:
            return -1, ""
        (ln,) = struct.unpack("<i", hdr)
        data = b""
        while len(data) < ln:
            chunk = s.recv(ln - len(data))
            if not chunk:
                break
            data += chunk
        req_id, _ptype = struct.unpack("<ii", data[:8])
        return req_id, data[8:-2].decode("utf-8", "replace")

    try:
        s.sendall(pkt(1, 3, pw))
        rid, _ = read()
        if rid == -1:
            return "rcon auth falhou"
        s.sendall(pkt(2, 2, cmd))
        _, out = read()
        return out or "(ok, sem output)"
    except OSError as e:
        return f"rcon erro: {e}"
    finally:
        s.close()


def dir_size(p: Path) -> str:
    total = 0
    if p.is_file():
        total = p.stat().st_size
    else:
        for root, _dirs, files in os.walk(p):
            for f in files:
                try:
                    total += (Path(root) / f).stat().st_size
                except OSError:
                    pass
    if total < 1024:
        return f"{total} B"
    if total < 1024 * 1024:
        return f"{total/1024:.1f} KiB"
    return f"{total/1024/1024:.1f} MiB"


SKIP_DIRS = {
    "backups",
    "logs",
    "crash-reports",
    "libraries",
    "versions",
    "mods",
    "config",
    "cache",
    ".cache",
    "lost+found",
    "datapacks",
    "defaultconfigs",
}
MARKER = ".l7-world"


def _is_world_dir(p: Path) -> bool:
    if not p.is_dir() or p.name.startswith(".") or p.name in SKIP_DIRS:
        return False
    if (p / "level.dat").exists() or (p / MARKER).exists():
        return True
    return False


MC_UID = int(os.environ.get("MC_UID", "1000"))
MC_GID = int(os.environ.get("MC_GID", "1000"))


def chown_mc(path: Path):
    try:
        os.chown(path, MC_UID, MC_GID)
        if path.is_dir():
            for root, dirs, files in os.walk(path):
                os.chown(root, MC_UID, MC_GID)
                for name in dirs + files:
                    try:
                        os.chown(str(Path(root) / name), MC_UID, MC_GID)
                    except OSError:
                        pass
    except OSError:
        pass


def mark_world(p: Path):
    p.mkdir(parents=True, exist_ok=True)
    (p / MARKER).write_text("world\n")
    chown_mc(p)


def list_worlds():
    out = []
    active = level_name()
    seen = set()
    if DATA.exists():
        for p in sorted(DATA.iterdir()):
            if not _is_world_dir(p):
                continue
            if not (p / MARKER).exists() and (p / "level.dat").exists():
                mark_world(p)
            seen.add(p.name)
            out.append(
                {
                    "name": p.name,
                    "size": dir_size(p),
                    "active": p.name == active,
                }
            )
    if active not in seen:
        dest = DATA / active
        mark_world(dest)
        out.insert(
            0,
            {"name": active, "size": dir_size(dest), "active": True},
        )
    return out


def level_name() -> str:
    props = DATA / "server.properties"
    if props.exists():
        for line in props.read_text(errors="replace").splitlines():
            if line.startswith("level-name="):
                return line.split("=", 1)[1].strip() or "world"
    return "world"


def set_level(name: str):
    props = DATA / "server.properties"
    text = props.read_text(errors="replace") if props.exists() else ""
    if "level-name=" in text:
        lines = []
        for line in text.splitlines(True):
            if line.startswith("level-name="):
                lines.append(f"level-name={name}\n")
            else:
                lines.append(line)
        props.write_text("".join(lines))
    else:
        props.write_text(text + f"\nlevel-name={name}\n")
    k8s(
        "PATCH",
        f"/apis/apps/v1/namespaces/{NS}/deployments/{DEPLOY}",
        {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "minecraft",
                                "env": [{"name": "LEVEL", "value": name}],
                            }
                        ]
                    }
                }
            }
        },
    )


def human_backups():
    BACKUPS.mkdir(parents=True, exist_ok=True)
    rows = []
    for p in sorted(BACKUPS.glob("*"), reverse=True):
        if p.is_file():
            rows.append({"name": p.name, "size": dir_size(p)})
    return rows


def users_blob() -> str:
    parts = []
    for name in ("ops.json", "whitelist.json", "banned-players.json", "usercache.json"):
        p = DATA / name
        parts.append(f"## {name}\n")
        parts.append(p.read_text(errors="replace") if p.exists() else "(ausente)")
        parts.append("\n")
    return "".join(parts)


def ctx(**extra):
    try:
        rep = replicas()
        st = "Running" if rep else "Stopped"
    except Exception as e:
        rep, st = -1, str(e)
    try:
        rcon_probe = rcon("list")
        rcon_ok = "up" if not rcon_probe.startswith("rcon") else rcon_probe[:40]
    except Exception as e:
        rcon_ok = str(e)
    extra.setdefault("rcon_out", session.pop("rcon_out", ""))
    return dict(
        user=session.get("user"),
        flashes=list(request.args.getlist("m"))
        + ([session.pop("msg")] if session.get("msg") else []),
        status=st,
        deploy=DEPLOY,
        replicas=rep,
        rcon_ok=rcon_ok,
        disk=dir_size(DATA) if DATA.exists() else "n/a",
        worlds=list_worlds(),
        level=level_name(),
        backups=human_backups(),
        users=users_blob(),
        server_type=server_type(),
        server_version=server_version(),
        server_types=SERVER_TYPES,
        jars=list_jars(),
        jar_dir=jar_kind()[0],
        jar_enabled=jar_kind()[2],
        jar_label=jar_kind()[3],
        jar_hint=jar_kind()[4],
        **extra,
    )


@app.get("/")
def index():
    return render_template_string(HTML, **ctx())


@app.post("/login")
def login():
    u = request.form.get("username", "")
    p = request.form.get("password", "")
    if secrets.compare_digest(u, ADMIN_USER) and ADMIN_PASSWORD and secrets.compare_digest(p, ADMIN_PASSWORD):
        session["user"] = ADMIN_USER
        return redirect(url_for("index"))
    session["msg"] = "login inválido"
    return redirect(url_for("index"))


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.post("/power")
@login_required
def power():
    action = request.form.get("action")
    if action == "on":
        scale(1)
        session["msg"] = "scale=1"
    elif action == "off":
        try:
            rcon("save-all flush")
        except Exception:
            pass
        scale(0)
        session["msg"] = "scale=0"
    elif action == "restart":
        try:
            rcon("save-all flush")
        except Exception:
            pass
        scale(0)
        scale(1)
        session["msg"] = "restart"
    return redirect(url_for("index"))


@app.post("/rcon", endpoint="rcon")
@login_required
def rcon_cmd():
    session["rcon_out"] = rcon(request.form.get("cmd", "list"))
    return redirect(url_for("index"))


@app.post("/world")
@login_required
def world_act():
    name = request.form.get("world", "")
    if not SAFE_NAME.match(name):
        session["msg"] = "nome inválido"
        return redirect(url_for("index"))
    action = request.form.get("action")
    src = DATA / name
    if action == "backup":
        BACKUPS.mkdir(parents=True, exist_ok=True)
        try:
            rcon("save-all flush")
        except Exception:
            pass
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = BACKUPS / f"{name}-{stamp}.tgz"
        with tarfile.open(dest, "w:gz") as tar:
            tar.add(src, arcname=name)
        session["msg"] = f"bkp {dest.name}"
    elif action == "activate":
        try:
            rcon("save-all flush")
        except Exception:
            pass
        scale(0)
        set_level(name)
        scale(1)
        session["msg"] = f"ativo={name}; os outros ficam na lista, inativos"
    elif action == "delete":
        if name == level_name():
            session["msg"] = "não apaga o mundo ativo — ative outro primeiro"
            return redirect(url_for("index"))
        if name in SKIP_DIRS or name.startswith("."):
            session["msg"] = "nome protegido"
            return redirect(url_for("index"))
        if not src.is_dir():
            session["msg"] = "mundo ausente"
            return redirect(url_for("index"))
        shutil.rmtree(src)
        session["msg"] = f"apagado {name}"
    return redirect(url_for("index"))


@app.post("/world/new")
@login_required
def world_new():
    name = request.form.get("name", "").strip()
    if not SAFE_NAME.match(name):
        session["msg"] = "nome inválido"
        return redirect(url_for("index"))
    dest = DATA / name
    if dest.exists() and not dest.is_dir():
        session["msg"] = "nome conflita com arquivo"
        return redirect(url_for("index"))
    if dest.exists() and ((dest / "level.dat").exists() or (dest / MARKER).exists()):
        session["msg"] = f"{name} já está na lista"
        return redirect(url_for("index"))
    mark_world(dest)
    session["msg"] = f"{name} criado (inativo). Use Ativar para ligar só esse."
    return redirect(url_for("index"))


@app.post("/world/import")
@login_required
def world_import():
    name = request.form.get("name", "").strip()
    if not SAFE_NAME.match(name):
        return import_reply(False, "nome inválido", 400)
    f = request.files.get("file")
    if not f or not f.filename:
        return import_reply(False, "arquivo ausente", 400)
    dest = DATA / name
    tmp = DATA / f".import-{name}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    chown_mc(tmp)
    fname = Path(f.filename).name.lower()
    safe_fn = re.sub(r"[^A-Za-z0-9._-]", "_", fname) or "world.bin"
    path = tmp / safe_fn
    try:
        f.save(path)
        chown_mc(path)
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir()
        if fname.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                z.extractall(dest)
        else:
            with tarfile.open(path) as t:
                t.extractall(dest, filter="data")
        kids = [p for p in dest.iterdir() if p.name != safe_fn]
        if len(kids) == 1 and kids[0].is_dir() and (
            (kids[0] / "level.dat").exists() or (kids[0] / MARKER).exists()
        ):
            inner = kids[0]
            for item in inner.iterdir():
                shutil.move(str(item), dest / item.name)
            inner.rmdir()
        if path.exists():
            path.unlink()
        shutil.rmtree(tmp, ignore_errors=True)
        mark_world(dest)
        return import_reply(True, f"{name} importado (inativo). Ative na lista.")
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return import_reply(False, f"import falhou: {e}", 500)


@app.post("/server")
@login_required
def server_apply():
    typ = (request.form.get("type") or "").strip().upper()
    ver = (request.form.get("version") or "").strip()
    if typ not in SERVER_TYPES:
        session["msg"] = "tipo inválido"
        return redirect(url_for("index"))
    if not SAFE_VER.match(ver):
        session["msg"] = "versão inválida (ex. LATEST ou 1.21.4)"
        return redirect(url_for("index"))
    try:
        rcon("save-all flush")
    except Exception:
        pass
    scale(0)
    patch_container_env({"TYPE": typ, "VERSION": ver})
    scale(1)
    session["msg"] = f"TYPE={typ} VERSION={ver} — pod vai baixar o jar do loader"
    return redirect(url_for("index"))


@app.post("/jar")
@login_required
def jar_act():
    name = request.form.get("name", "")
    if not SAFE_JAR.match(name):
        session["msg"] = "jar inválido"
        return redirect(url_for("index"))
    _kind, folder, enabled, _lab, _hint = jar_kind()
    path = folder / name
    if request.form.get("action") == "delete":
        if path.is_file():
            path.unlink()
            session["msg"] = f"removido {name}"
        else:
            session["msg"] = "jar ausente"
    return redirect(url_for("index"))


@app.post("/jar/upload")
@login_required
def jar_upload():
    _kind, folder, enabled, _lab, _hint = jar_kind()
    if not enabled:
        return import_reply(False, "ative um TYPE com mods/plugins primeiro", 400)
    f = request.files.get("file")
    if not f or not f.filename:
        return import_reply(False, "arquivo ausente", 400)
    fname = Path(f.filename).name
    if not SAFE_JAR.match(fname):
        return import_reply(False, "só .jar com nome simples", 400)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / fname
    try:
        f.save(dest)
        chown_mc(dest)
        chown_mc(folder)
        return import_reply(True, f"{fname} em {folder.name} — restart o jogo pra carregar")
    except Exception as e:
        return import_reply(False, f"upload falhou: {e}", 500)


@app.post("/backup")
@login_required
def backup_act():
    name = request.form.get("name", "")
    if not SAFE_NAME.match(name.replace(".tgz", "x")) and not re.match(
        r"^[A-Za-z0-9._-]+\.(tgz|tar\.gz)$", name
    ):
        session["msg"] = "nome inválido"
        return redirect(url_for("index"))
    path = BACKUPS / name
    if not path.is_file():
        session["msg"] = "bkp ausente"
        return redirect(url_for("index"))
    action = request.form.get("action")
    if action == "delete":
        path.unlink()
        session["msg"] = "apagado"
    elif action == "restore":
        level = level_name()
        target = DATA / level
        try:
            rcon("save-all flush")
        except Exception:
            pass
        scale(0)
        if target.exists():
            shutil.rmtree(target)
        target.mkdir()
        with tarfile.open(path) as t:
            t.extractall(DATA)
        # if archive was world-name/... extract already at DATA
        scale(1)
        session["msg"] = f"restore {name}"
    return redirect(url_for("index"))


@app.post("/user")
@login_required
def user_act():
    player = request.form.get("player", "").strip()
    if not re.match(r"^[A-Za-z0-9_]{1,16}$", player):
        session["msg"] = "nick inválido"
        return redirect(url_for("index"))
    mapping = {
        "op": f"op {player}",
        "deop": f"deop {player}",
        "whitelist_add": f"whitelist add {player}",
        "whitelist_remove": f"whitelist remove {player}",
        "kick": f"kick {player}",
        "ban": f"ban {player}",
        "pardon": f"pardon {player}",
    }
    cmd = mapping.get(request.form.get("action", ""))
    if not cmd:
        session["msg"] = "ação inválida"
        return redirect(url_for("index"))
    session["rcon_out"] = rcon(cmd)
    session["msg"] = cmd
    return redirect(url_for("index"))


if __name__ == "__main__":
    BACKUPS.mkdir(parents=True, exist_ok=True)
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        threaded=True,
    )
