#!/usr/bin/env python3
"""Direct transactional CSS overlay deployment; never edits protected HTML A."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any


HOST = "pi-con@192.168.1.51"
SSH_KEY = "/home/don_julius/.ssh/picon_codex_ed25519"
KNOWN_HOSTS = "/home/don_julius/.ssh/known_hosts"
PACKAGE = Path(__file__).resolve().parent
CSS_NAME = "photo-fullscreen.css"
CSS_SHA256 = "930c2b2a135a8ab8502d1a6768691f89c015d878fae75848e344ecad5c68b375"
OLD_A = "209a58508c64961d859ca44f75eae5101f1ff10377f8e56cc2c3e224c13e7bcc"
OLD_D = "f8557fc0c165343b368ed068cac2b63a88ee8f091272a7292c1fd49d4d8354d3"
ORIGINAL_UI_SHA256 = "a9cb430f575b9c70c0248e031c3cf3439ca4e32f5d04adf911e58f9a5c864606"
HTML = Path("/home/pi-con/pi-con/.venv/lib/python3.13/site-packages/pi_con/static/index.html")
UI = HTML.parent.parent / "ui.py"
CSS = HTML.parent / CSS_NAME
STATE = Path("/var/lib/picon-display-pilot/state.json")
BACKUP_A = Path("/var/lib/picon-display-pilot/backup-A/index.html")
JOURNAL = Path("/var/lib/picon-display-pilot/operations.jsonl")
D_STAGED = Path("/home/pi-con/.cache/picon-ui-pilot/variant-D/index.html")
ARCHIVE = Path("/var/backups/picon-photo-css-direct")
BOOT_GUARD = "picon-ui-pilot-boot-restore.service"
TIMERS = ("picon-ui-pilot-rollback.timer", "picon-ui-pilot-health.timer")
MAX_UI = 2 * 1024 * 1024
MAX_SMALL = 64 * 1024


class DeployError(RuntimeError):
    pass


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _patch_anchor_texts() -> tuple[str, str, str]:
    """Canonical source anchors shared by the patcher and remote preflight."""
    return (
        'MODEL_PATTERN = re.compile(r"[A-Za-z0-9_\\-.:/]{0,80}")\n',
        '        page = files("pi_con").joinpath("static/index.html").read_text(encoding="utf-8")\n',
        '        elif path == "/static/hls.min.js":\n',
    )


def _normalized_ui_text(source: bytes) -> tuple[str, bool]:
    has_crlf = b"\r\n" in source
    if has_crlf and b"\n" in source.replace(b"\r\n", b""):
        raise DeployError("ui_source_mixed_line_endings")
    try:
        return source.decode("utf-8").replace("\r\n", "\n"), has_crlf
    except UnicodeDecodeError as exc:
        raise DeployError("ui_source_not_utf8") from exc


def _stat_mode_token(mode: int) -> str:
    """GNU stat %a is unpadded (for example 700, not 0700)."""
    return format(stat.S_IMODE(mode), "o")


def _check_path_chain(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:-1]:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise DeployError(f"unsafe_path_component:{current}")


def _require_dir(path: Path, allowed: set[tuple[int, int, int]]) -> os.stat_result:
    _check_path_chain(path / "_sentinel")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise DeployError(f"directory_type_invalid:{path}")
    current = (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
    if current not in allowed:
        expected = ",".join(f"{uid}:{gid}:{mode:04o}" for uid, gid, mode in sorted(allowed))
        raise DeployError(f"directory_metadata_invalid:{path}:actual={current[0]}:{current[1]}:{current[2]:04o}:expected={expected}")
    return info


def read_regular(path: Path, limit: int, *, uid: int | None = None, gid: int | None = None,
                 mode: int | None = None) -> tuple[bytes, os.stat_result]:
    if not path.is_absolute():
        raise DeployError(f"path_not_absolute:{path}")
    _check_path_chain(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise DeployError(f"file_metadata_invalid:{path}")
        if uid is not None and before.st_uid != uid:
            raise DeployError(f"file_uid_invalid:{path}:{before.st_uid}")
        if gid is not None and before.st_gid != gid:
            raise DeployError(f"file_gid_invalid:{path}:{before.st_gid}")
        actual_mode = stat.S_IMODE(before.st_mode)
        if mode is not None and actual_mode != mode:
            raise DeployError(f"file_mode_invalid:{path}:expected={mode:04o}:actual={actual_mode:04o}")
        chunks = bytearray()
        while len(chunks) <= limit:
            block = os.read(fd, min(65536, limit + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        after = os.fstat(fd)
        if (len(chunks) > limit or
                (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
                 before.st_ctime_ns, before.st_uid, before.st_gid, before.st_nlink) !=
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
                 after.st_ctime_ns, after.st_uid, after.st_gid, after.st_nlink)):
            raise DeployError(f"file_changed_during_read:{path}")
        return bytes(chunks), before
    finally:
        os.close(fd)


def _replace_once(text: str, old: str, new: str, name: str) -> str:
    count = text.count(old)
    if count != 1:
        raise DeployError(f"ui_patch_anchor_{name}_count={count}")
    return text.replace(old, new, 1)


def patch_ui(source: bytes) -> bytes:
    """Patch only three unique response-path anchors, preserving line endings."""
    text, has_crlf = _normalized_ui_text(source)
    if "PHOTO_FULLSCREEN_CSS_SHA256" in text or CSS_NAME in text:
        raise DeployError("ui_source_already_patched_or_ambiguous")
    model_line, page_line, route_line = _patch_anchor_texts()
    constants = model_line + (
        f'PHOTO_FULLSCREEN_CSS_SHA256 = "{CSS_SHA256}"\n'
        'PHOTO_FULLSCREEN_CSS_URL = "/static/photo-fullscreen.css"\n'
    )
    text = _replace_once(text, model_line, constants, "css_constants")
    block = page_line + (
        "        try:\n"
        '            photo_css = files("pi_con").joinpath("static/photo-fullscreen.css").read_bytes()\n'
        "        except FileNotFoundError:\n"
        "            photo_css = None\n"
        "        if photo_css is not None and __import__(\"hashlib\").sha256(photo_css).hexdigest() != PHOTO_FULLSCREEN_CSS_SHA256:\n"
        '            logger.error("Ignoring photo fullscreen stylesheet with unexpected SHA-256")\n'
        "            photo_css = None\n"
        "        if photo_css is not None:\n"
        '            if page.count("</head>") != 1 or PHOTO_FULLSCREEN_CSS_URL in page:\n'
        '                logger.error("Ignoring photo fullscreen stylesheet: HTML insertion point is ambiguous")\n'
        "                photo_css = None\n"
        "            else:\n"
        '                page = page.replace("</head>", f\'<link rel="stylesheet" href="{PHOTO_FULLSCREEN_CSS_URL}"></head>\', 1)\n'
        "        self.photo_fullscreen_css = photo_css\n"
    )
    text = _replace_once(text, page_line, block, "page_loader")
    route = (
        '        elif path == PHOTO_FULLSCREEN_CSS_URL and self.server.photo_fullscreen_css is not None:\n'
        '            self._send(200, "text/css; charset=utf-8", self.server.photo_fullscreen_css)\n'
        + route_line
    )
    text = _replace_once(text, route_line, route, "css_route")
    if has_crlf:
        text = text.replace("\n", "\r\n")
    patched = text.encode("utf-8")
    compile(patched, str(UI), "exec")
    return patched


def validate_state(state: Any) -> None:
    checks = {
        "schema": type(state.get("schema")) is int and state.get("schema") == 1,
        "active": type(state.get("active")) is bool and state.get("active") is False,
        "phase": state.get("phase") == "restored_a",
        # Match the V3 guard: restart_pending is optional in schema 1 and the
        # guard treats only truthy values as pending (state.get(...)).
        "restart_pending": not state.get("restart_pending"),
        "target": state.get("target") == str(HTML),
        "backup": state.get("backup") == str(BACKUP_A),
        "a_sha256": state.get("a_sha256") == OLD_A,
        "d_sha256": state.get("d_sha256") == OLD_D,
    } if isinstance(state, dict) else {"state_object": False}
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        observed = {key: state.get(key, "<missing>") for key in (
            "schema", "active", "phase", "restart_pending", "target", "backup", "a_sha256", "d_sha256"
        )} if isinstance(state, dict) else {"type": type(state).__name__}
        raise DeployError("v3_state_incompatible:failed=" + ",".join(failed) +
                          ":observed=" + json.dumps(observed, sort_keys=True))


def _run(args: list[str], timeout: int = 20, *, phase: str = "command") -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        raise DeployError(_command_failure(args, result, phase))
    return result


def _safe_diagnostic(value: str, limit: int = 500) -> str:
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    text = re.sub(
        r"(?i)\b(password|passphrase|token|secret|api[_-]?key)\b\s*(?:=|:)\s*[^\s,;]+",
        r"\1=<redacted>", text,
    )
    return text[:limit] if text else "<empty>"


def _command_failure(args: list[str], result: subprocess.CompletedProcess[str], phase: str = "command") -> str:
    command = Path(args[0]).name if args else "unknown"
    safe_phase = re.sub(r"[^A-Za-z0-9_.:-]", "_", phase)[:80]
    return (f"command_failed:{command}:phase={safe_phase}:rc={result.returncode}:"
            f"stdout={_safe_diagnostic(result.stdout or '')}:"
            f"stderr={_safe_diagnostic(result.stderr or '')}")


def _readonly_remote_diagnostic(script_sha: str, package_id: str) -> str:
    """Build a read-only root diagnostic for every pre-transaction gate."""
    # The preceding version was the payload used for the last reported apply.
    previous_script_sha = "fa3d0e0d186f1775629b05bcdb7f600235f8a86016e3d6582df82c4217fe0d93"
    previous_package_id = sha((previous_script_sha + CSS_SHA256).encode())
    constants = {
        "HTML": str(HTML), "UI": str(UI), "CSS": str(CSS), "STATE": str(STATE),
        "BACKUP_A": str(BACKUP_A), "JOURNAL": str(JOURNAL), "D_STAGED": str(D_STAGED),
        "ARCHIVE": str(ARCHIVE), "BOOT_GUARD": BOOT_GUARD, "TIMERS": list(TIMERS),
        "OLD_A": OLD_A, "OLD_D": OLD_D, "ORIGINAL_UI_SHA256": ORIGINAL_UI_SHA256,
        "PATCH_ANCHORS": _patch_anchor_texts(), "CSS_SHA256": CSS_SHA256,
        "SCRIPT_SHA256": script_sha, "PACKAGE_ID": package_id,
        "STAGE_SCRIPT_HASHES": {package_id: script_sha, previous_package_id: previous_script_sha},
    }
    preamble = "import json\nC = " + repr(constants) + "\n"
    return preamble + r'''import hashlib, json, os, re, stat, subprocess, sys, urllib.request
failures = []
def emit(label, status, detail):
    text = " ".join(str(detail).split())
    print("CHECK=%s RESULT=%s DETAIL=%s" % (label, status, text[:900] or "<empty>"), flush=True)
    if status not in {"PASS", "INFO"}: failures.append(label)
def run(label, argv, expected_rc=(0,), expected_out=None):
    try:
        p = subprocess.run(argv, text=True, capture_output=True, timeout=10, check=False)
        ok = p.returncode in expected_rc and (expected_out is None or p.stdout.strip() == expected_out)
        detail = "rc=%s stdout=%r stderr=%r" % (p.returncode, p.stdout.strip()[:300], p.stderr.strip()[:300])
        emit(label, "PASS" if ok else "FAIL", detail)
        return p
    except Exception as e:
        emit(label, "FAIL", type(e).__name__ + ":" + str(e))
        return None
def safe_path(path):
    p = os.path.abspath(path)
    cur = "/"
    for part in p.split("/")[1:-1]:
        cur = os.path.join(cur, part)
        s = os.lstat(cur)
        if stat.S_ISLNK(s.st_mode) or not stat.S_ISDIR(s.st_mode):
            raise ValueError("unsafe_parent=" + cur)
    return p
def file(label, path, max_size, owners=None, modes=None, expected_sha=None):
    try:
        path = safe_path(path)
        s = os.lstat(path)
        mode = stat.S_IMODE(s.st_mode)
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_size > max_size:
            raise ValueError("type/link/size=%s/%s/%s" % (stat.S_IFMT(s.st_mode), s.st_nlink, s.st_size))
        if owners is not None and (s.st_uid, s.st_gid) not in owners:
            raise ValueError("owner=%s:%s" % (s.st_uid, s.st_gid))
        if modes is not None and mode not in modes:
            raise ValueError("mode=%04o" % mode)
        with open(path, "rb") as f: data = f.read(max_size + 1)
        digest = hashlib.sha256(data).hexdigest()
        if len(data) > max_size: raise ValueError("size_limit")
        if expected_sha and digest != expected_sha: raise ValueError("sha256=" + digest)
        emit(label, "PASS", "owner=%s:%s mode=%04o size=%s sha256=%s" % (s.st_uid, s.st_gid, mode, len(data), digest))
        return data, s
    except FileNotFoundError:
        emit(label, "FAIL", "absent")
    except ValueError as e:
        emit(label, "FAIL", "ValueError:" + str(e))
    except Exception as e:
        emit(label, "FAIL", type(e).__name__ + ":" + str(e))
    return None, None
def directory(label, path, allowed):
    try:
        s = os.lstat(path); meta = (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode))
        ok = stat.S_ISDIR(s.st_mode) and not stat.S_ISLNK(s.st_mode) and meta in allowed
        emit(label, "PASS" if ok else "FAIL", "owner=%s:%s mode=%04o type=%s expected=%s" %
             (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode), "directory" if stat.S_ISDIR(s.st_mode) else "other", sorted(allowed)))
        return ok
    except FileNotFoundError:
        emit(label, "FAIL", "absent"); return False
    except Exception as e:
        emit(label, "FAIL", type(e).__name__ + ":" + str(e)); return False
def http(label, path, expected_status, expected_body=None, forbidden=None):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080" + path, timeout=5) as r:
            body = r.read(2 * 1024 * 1024)
            ok = r.status == expected_status and (expected_body is None or body == expected_body) and (forbidden is None or forbidden not in body)
            emit(label, "PASS" if ok else "FAIL", "status=%s bytes=%s" % (r.status, len(body)))
            return body if ok else body
    except Exception as e:
        emit(label, "FAIL", type(e).__name__ + ":" + str(e)); return b""

print("DIAGNOSTIC_MODE=READ_ONLY", flush=True)
for path, allowed in ((os.path.dirname(C["STATE"]), {(0,0,0o700)}),
                      (os.path.dirname(C["BACKUP_A"]), {(0,0,0o700)}),
                      (os.path.dirname(C["HTML"]), {(0,0,0o755),(1000,1000,0o775),(1000,1000,0o755)})):
    directory("directory:" + path, path, allowed)
state_bytes, _ = file("state.json", C["STATE"], 65536, {(0,0)}, {0o600})
if state_bytes:
    try:
        state = json.loads(state_bytes)
        checks = {
          "schema": type(state.get("schema")) is int and state.get("schema") == 1,
          "active": type(state.get("active")) is bool and state.get("active") is False,
          "phase": state.get("phase") == "restored_a", "restart_pending": not state.get("restart_pending"),
          "target": state.get("target") == C["HTML"], "backup": state.get("backup") == C["BACKUP_A"],
          "a_sha256": state.get("a_sha256") == C["OLD_A"], "d_sha256": state.get("d_sha256") == C["OLD_D"]}
        emit("state_fields", "PASS" if all(checks.values()) else "FAIL",
             json.dumps({k:{"value":state.get(k,"<absent>"),"type":type(state[k]).__name__ if k in state else "absent"} for k in checks}, separators=(",",":")))
    except Exception as e: emit("state_json", "FAIL", type(e).__name__ + ":" + str(e))
a, _ = file("production_A", C["HTML"], 2*1024*1024, expected_sha=C["OLD_A"])
file("backup_A", C["BACKUP_A"], 2*1024*1024, modes={0o600}, expected_sha=C["OLD_A"])
file("staged_D", C["D_STAGED"], 2*1024*1024, expected_sha=C["OLD_D"])
ui, ui_meta = file("ui.py", C["UI"], 2*1024*1024, owners={(0,0),(1000,1000)}, expected_sha=C["ORIGINAL_UI_SHA256"])
if ui is not None:
    mode = stat.S_IMODE(ui_meta.st_mode)
    emit("ui_mode", "PASS" if mode in {0o644,0o775} and not (mode == 0o775 and (ui_meta.st_uid,ui_meta.st_gid)!=(1000,1000)) else "FAIL",
         "mode=%04o owner=%s:%s" % (mode,ui_meta.st_uid,ui_meta.st_gid))
    try:
        decoded=ui.decode("utf-8")
        has_crlf="\r\n" in decoded
        mixed=has_crlf and "\n" in decoded.replace("\r\n", "")
        normalized=decoded.replace("\r\n", "\n")
        counts=[normalized.count(anchor) for anchor in C["PATCH_ANCHORS"]]
        unique=counts == [1,1,1] and not mixed
        original=hashlib.sha256(ui).hexdigest() == C["ORIGINAL_UI_SHA256"]
        not_patched="PHOTO_FULLSCREEN_CSS_SHA256" not in normalized and "photo-fullscreen.css" not in normalized
        emit("ui_patch_anchors", "PASS" if unique and original and not_patched else "FAIL",
             "counts=%r newline=%s mixed=%s original_sha=%s already_patched=%s"%
             (counts,"CRLF" if has_crlf else "LF",mixed,original,not_patched))
    except UnicodeDecodeError as e:
        emit("ui_patch_anchors", "FAIL", "ui_source_not_utf8:"+str(e))
file("operations.jsonl", C["JOURNAL"], 64*1024*1024, {(0,0)}, {0o600})
css = C["CSS"]
if os.path.lexists(css): emit("css_absent", "FAIL", "path_exists_or_symlink")
else: emit("css_absent", "PASS", "absent")
run("service_active", ["/usr/bin/systemctl","is-active","pi-con.service"], (0,), "active")
page = http("http_root", "/", 200, forbidden=b"/static/photo-fullscreen.css")
http("http_healthz", "/healthz", 200, b"ok")
guard = run("boot_guard_properties", ["/usr/bin/systemctl","show",C["BOOT_GUARD"],"--property=Result,ExecMainStatus,ActiveState"])
if guard:
    ok = guard.returncode == 0 and all(x in guard.stdout for x in ("Result=success","ExecMainStatus=0","ActiveState=active"))
    emit("boot_guard_ready", "PASS" if ok else "FAIL", "rc=%s stdout=%r stderr=%r"%(guard.returncode,guard.stdout.strip()[:300],guard.stderr.strip()[:300]))
run("boot_guard_enabled", ["/usr/bin/systemctl","is-enabled",C["BOOT_GUARD"]], (0,), "enabled")
for timer in C["TIMERS"]:
    run("timer_inactive:"+timer,["/usr/bin/systemctl","is-active",timer],(0,3),"inactive")
    run("timer_disabled:"+timer,["/usr/bin/systemctl","is-enabled",timer],(0,1),"disabled")
archive = C["ARCHIVE"]
if not os.path.lexists(archive):
    emit("photo_archive", "PASS", "absent; apply is permitted to create it")
else:
    directory("photo_archive", archive, {(0,0,0o700)})
if os.path.isdir(archive) and not os.path.islink(archive):
    try:
        names = sorted(os.listdir(archive))
        emit("archive_entries", "PASS", repr(names[:80]))
        active = []
        for name in names:
            if not name.startswith("txn-"): continue
            d = os.path.join(archive,name)
            try:
                ds = os.lstat(d)
                raw, _ = file("transaction:"+name, os.path.join(d,"transaction.json"), 65536, {(0,0)}, {0o600})
                if raw is None: continue
                tx = json.loads(raw)
                if tx.get("transaction_id") != name[4:]: emit("transaction_id:"+name,"FAIL","directory/manifest mismatch"); continue
                status = tx.get("status")
                emit("transaction_status:"+name,"PASS" if status in {"rolled_back","installed"} else "FAIL",
                     "status=%r phase=%r failure_stage=%r failure=%r rollback_stage=%r rollback_failure=%r" %
                     (status,tx.get("phase"),tx.get("failure_stage"),tx.get("failure"),tx.get("rollback_failure_stage"),tx.get("rollback_failure")))
                snap, _ = file("snapshot:"+name,os.path.join(d,"ui.py.original"),2*1024*1024,{(0,0)},{0o400},tx.get("original_ui_sha256"))
                if status in {"prepared","files_installed","installed","rollback_failed"}: active.append(name)
            except Exception as e: emit("transaction:"+name,"FAIL",type(e).__name__+":"+str(e))
        emit("no_active_photo_transaction","PASS" if not active else "FAIL",repr(active))
        for lock in ("deploy.lock","installer.lock"):
            p=os.path.join(archive,lock)
            if os.path.lexists(p):
                s=os.lstat(p); ok=stat.S_ISREG(s.st_mode) and not stat.S_ISLNK(s.st_mode) and (s.st_uid,s.st_gid)==(0,0) and stat.S_IMODE(s.st_mode)==0o600 and s.st_nlink==1
                emit("lock_file:"+lock,"PASS" if ok else "FAIL","owner=%s:%s mode=%04o links=%s"%(s.st_uid,s.st_gid,stat.S_IMODE(s.st_mode),s.st_nlink))
            else: emit("lock_file:"+lock,"PASS","absent (apply would create deploy.lock)")
        locks=run("active_lock_listing",["/usr/bin/lslocks","-o","COMMAND,PID,TYPE,MODE,PATH"])
        if locks:
            rows=[x for x in locks.stdout.splitlines() if archive in x]
            emit("no_active_archive_lock","PASS" if not rows else "FAIL",repr(rows))
    except Exception as e: emit("archive_inventory","FAIL",type(e).__name__+":"+str(e))

for root, expected_owner, expected_mode, expected_names in (("/tmp",(1000,1000),0o700,{"deploy_photo_css_direct.py","photo-fullscreen.css"}),
    ("/root",(0,0),0o700,{"deploy_photo_css_direct.py","photo-fullscreen.css"})):
    prefix="picon-photo-direct-"
    try: candidates=sorted(os.path.join(root,n) for n in os.listdir(root) if n.startswith(prefix))
    except Exception as e: emit("stage_scan:"+root,"FAIL",type(e).__name__+":"+str(e)); continue
    emit("stage_scan:"+root,"PASS",repr(candidates[:40]))
    for d in candidates[:40]:
        try:
            suffix=os.path.basename(d)[len(prefix):]
            expected_script=C["STAGE_SCRIPT_HASHES"].get(suffix)
            if expected_script is None:
                emit("historical_stage:"+d,"INFO","versioned stage does not match the current or last-attempt package id; not used by this invocation")
                try:
                    for fn in sorted(os.listdir(d)):
                        fp=os.path.join(d,fn)
                        fs=os.lstat(fp)
                        if stat.S_ISREG(fs.st_mode) and not stat.S_ISLNK(fs.st_mode) and fs.st_nlink==1 and fs.st_size<=2*1024*1024:
                            with open(fp,"rb") as stream: digest=hashlib.sha256(stream.read(2*1024*1024+1)).hexdigest()
                            emit("historical_stage_file:"+fp,"INFO","owner=%s:%s mode=%04o sha256=%s"%(fs.st_uid,fs.st_gid,stat.S_IMODE(fs.st_mode),digest))
                        else:
                            emit("historical_stage_file:"+fp,"INFO","type=%s owner=%s:%s mode=%04o links=%s size=%s"%(stat.S_IFMT(fs.st_mode),fs.st_uid,fs.st_gid,stat.S_IMODE(fs.st_mode),fs.st_nlink,fs.st_size))
                except Exception as e:
                    emit("historical_stage_inventory:"+d,"INFO",type(e).__name__+":"+str(e))
                continue
            ds=os.lstat(d); meta=(ds.st_uid,ds.st_gid,stat.S_IMODE(ds.st_mode))
            ok=stat.S_ISDIR(ds.st_mode) and not stat.S_ISLNK(ds.st_mode) and meta==(expected_owner[0],expected_owner[1],expected_mode)
            emit("stage_dir:"+d,"PASS" if ok else "FAIL","owner=%s:%s mode=%04o"%(ds.st_uid,ds.st_gid,stat.S_IMODE(ds.st_mode)))
            entries=set(os.listdir(d)); emit("stage_inventory:"+d,"PASS" if entries==expected_names else "FAIL",repr(sorted(entries)))
            for fn in sorted(entries & expected_names):
                want=expected_script if fn.endswith(".py") else C["CSS_SHA256"]
                required_modes = ({0o700} if fn.endswith(".py") else {0o644}) if root=="/root" else None
                staged_file=os.path.join(d,fn)
                file("stage_file:"+d+"/"+fn,staged_file,2*1024*1024,expected_owner,required_modes,want)
                if root=="/root":
                    expected_mode=format(0o700 if fn.endswith(".py") else 0o644,"o")
                    stat_result=run("root_stage_shell_stat:"+d+"/"+fn,
                                    ["/usr/bin/stat","-c","%F|%u:%g:%a:%h",staged_file])
                    if stat_result:
                        actual=stat_result.stdout.strip()
                        expected="regular file|0:0:"+expected_mode+":1"
                        emit("root_stage_existing_file_guard:"+d+"/"+fn,
                             "PASS" if actual==expected else "FAIL",
                             "actual=%r expected=%r; deploy setup compares zero-padded mode against stat %%a"%(actual,expected))
        except ValueError as e: emit("stage_dir:"+d,"FAIL","ValueError:"+str(e))
        except Exception as e: emit("stage_dir:"+d,"FAIL",type(e).__name__+":"+str(e))
    for package in C["STAGE_SCRIPT_HASHES"]:
        expected_path=os.path.join(root,prefix+package)
        if not os.path.lexists(expected_path):
            emit("expected_stage:"+expected_path,"INFO","absent; apply setup creates this versioned stage before invoking the worker")

print("READ_ONLY_PREFLIGHT="+("PASS" if not failures else "FAIL")+" failed="+json.dumps(failures),flush=True)
sys.exit(0 if not failures else 2)
'''


def _diagnose_read_only() -> int:
    """Run pinned read-only checks over SSH; never stages, applies, or rolls back."""
    try:
        script_sha, _css_sha, package_id = _local_package()
    except (OSError, ValueError, DeployError) as exc:
        print("LOCAL_PACKAGE=FAIL phase=local_payload_validation "
              f"exception={type(exc).__name__}:{_safe_diagnostic(str(exc), 1000)}")
        return 2
    print(f"LOCAL_PACKAGE=PASS script_sha256={script_sha} css_sha256={CSS_SHA256} package_id={package_id}")
    control_dir = Path(tempfile.mkdtemp(prefix="picon-photo-diagnose-ssh."))
    os.chmod(control_dir, 0o700)
    control_path = str(control_dir / "%C")
    ssh_base = ["ssh", "-i", SSH_KEY, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", "ConnectTimeout=10",
                "-o", "ConnectionAttempts=1", "-o", "PreferredAuthentications=publickey",
                "-o", "ControlMaster=auto", "-o", "ControlPersist=300", "-o", f"ControlPath={control_path}"]
    payload = _readonly_remote_diagnostic(script_sha, package_id)
    try:
        master = subprocess.run(ssh_base + ["-MNf", HOST], text=True, capture_output=True,
                                timeout=30, check=False)
        print(f"SSH_STEP=control_master_start rc={master.returncode}")
        print("SSH_STEP_STDOUT=" + _safe_diagnostic(master.stdout or "", 1500))
        print("SSH_STEP_STDERR=" + _safe_diagnostic(master.stderr or "", 1500))
        if master.returncode:
            print("READ_ONLY_DIAGNOSTIC=SSH_BLOCKED")
            return master.returncode
        result = subprocess.run(ssh_base + [HOST, "sudo -n /usr/bin/python3 -I -"],
                                input=payload, text=True, capture_output=True, timeout=90, check=False)
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        print("SSH_DIAGNOSTIC phase=readonly_preflight timeout "
              f"stdout={_safe_diagnostic(stdout, 12000)} stderr={_safe_diagnostic(stderr, 4000)}", file=sys.stderr)
        return 124
    except OSError as exc:
        print(f"SSH_DIAGNOSTIC phase=readonly_preflight exception={type(exc).__name__}:{_safe_diagnostic(str(exc), 1000)}", file=sys.stderr)
        return 1
    finally:
        try:
            subprocess.run(ssh_base + ["-O", "exit", HOST], text=True, capture_output=True,
                           timeout=10, check=False)
        except subprocess.SubprocessError:
            pass
        shutil.rmtree(control_dir, ignore_errors=True)
    print(f"SSH_DIAGNOSTIC phase=readonly_preflight rc={result.returncode}")
    print("SSH_STDOUT=" + _safe_diagnostic(result.stdout or "", 12000))
    print("SSH_STDERR=" + _safe_diagnostic(result.stderr or "", 4000))
    print("READ_ONLY_DIAGNOSTIC=" + ("PASS" if result.returncode == 0 else "FINDINGS_OR_SSH_FAILURE"))
    return result.returncode


def _stage_probe(args: list[str], timeout: int = 20, *, phase: str = "user_stage_probe") -> subprocess.CompletedProcess[str]:
    """Run the stage probe; its exact NEED_UPLOAD response is a protocol signal."""
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout, check=False)
    if result.returncode == 0:
        return result
    # Some SSH/shell combinations report status 1 after the probe has emitted
    # its intentional sentinel. Accept only that exact, clean response; every
    # other nonzero result remains a hard failure. The post-upload probe must
    # still return COMPLETE before the package is used.
    if (result.returncode == 1 and result.stdout.strip() == "NEED_UPLOAD"
            and not result.stderr.strip()):
        return result
    raise DeployError(_command_failure(args, result, phase))


def _finish_user_stage(initial: subprocess.CompletedProcess[str], probe: Any,
                       upload: Any) -> None:
    """Transfer only after the explicit empty-stage signal, then re-verify."""
    result = initial
    if result.stdout.strip() == "NEED_UPLOAD":
        upload()
        result = probe()
    if result.returncode != 0 or result.stdout.strip() != "COMPLETE":
        raise DeployError("user_stage_not_verified")


def _http(path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080" + path, timeout=4) as response:
            return response.status, response.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(65536)
    except OSError as exc:
        detail = _safe_diagnostic(str(exc), 300)
        raise DeployError(f"http_unavailable:{path}:{type(exc).__name__}:{detail}") from exc


def _service_active() -> bool:
    return _run(["/usr/bin/systemctl", "is-active", "pi-con.service"]).stdout.strip() == "active"


def _wait_for_service_ready(timeout: float = 30.0, interval: float = 0.5) -> None:
    """Wait a bounded time for systemd and healthz after restart/restore."""
    started = time.monotonic()
    deadline = started + timeout
    attempts = 0
    last = "not_checked"
    while True:
        attempts += 1
        props = _run(["/usr/bin/systemctl", "show", "pi-con.service",
                      "--property=ActiveState,SubState,Result,ExecMainStatus"],
                     10, phase="post_restart_service_state").stdout
        values = dict(line.split("=", 1) for line in props.splitlines() if "=" in line)
        active = values.get("ActiveState", "unknown")
        if active == "failed":
            raise DeployError("pi_con_failed_during_readiness:"
                              + ",".join(f"{key}={values.get(key, '<missing>')}"
                                         for key in ("ActiveState", "SubState", "Result", "ExecMainStatus")))
        if active == "active":
            try:
                status, body = _http("/healthz")
            except DeployError as exc:
                if not str(exc).startswith("http_unavailable:/healthz:"):
                    raise
                last = str(exc)
            else:
                if status == 200 and body == b"ok":
                    return
                if status >= 500:
                    last = f"healthz_http_status={status}:body_bytes={len(body)}"
                elif status != 200:
                    raise DeployError(f"healthz_unexpected_http_status:{status}:body_bytes={len(body)}")
                else:
                    raise DeployError(f"healthz_unexpected_body:status=200:bytes={len(body)}:sha256={sha(body)}")
        else:
            last = "systemd_" + ",".join(f"{key}={values.get(key, '<missing>')}"
                                         for key in ("ActiveState", "SubState", "Result", "ExecMainStatus"))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            elapsed = time.monotonic() - started
            raise DeployError(f"pi_con_readiness_timeout:elapsed={elapsed:.2f}s:attempts={attempts}:last={last}")
        time.sleep(min(interval, remaining))


def _v3_status() -> None:
    show = _run(["/usr/bin/systemctl", "show", BOOT_GUARD,
                 "--property=Result,ExecMainStatus,ActiveState"], 10).stdout
    if not all(token in show for token in ("Result=success", "ExecMainStatus=0", "ActiveState=active")):
        raise DeployError("v3_boot_guard_not_successful")
    if _run(["/usr/bin/systemctl", "is-enabled", BOOT_GUARD], 10).stdout.strip() != "enabled":
        raise DeployError("v3_boot_guard_not_enabled")
    for timer in TIMERS:
        result = subprocess.run(["/usr/bin/systemctl", "is-active", timer], text=True,
                                capture_output=True, timeout=10, check=False)
        if result.stdout.strip() != "inactive" or result.returncode not in (0, 3):
            raise DeployError(f"v3_timer_active:{timer}")
        result = subprocess.run(["/usr/bin/systemctl", "is-enabled", timer], text=True,
                                capture_output=True, timeout=10, check=False)
        if result.stdout.strip() != "disabled" or result.returncode not in (0, 1):
            raise DeployError(f"v3_timer_enabled_or_unknown:{timer}")


def _state_and_production() -> tuple[dict[str, Any], bytes, bytes]:
    _require_dir(STATE.parent, {(0, 0, 0o700)})
    _require_dir(BACKUP_A.parent, {(0, 0, 0o700)})
    _require_dir(HTML.parent, {(0, 0, 0o755), (1000, 1000, 0o775),
                               (1000, 1000, 0o755)})
    state_bytes, _ = read_regular(STATE, MAX_SMALL, uid=0, gid=0, mode=0o600)
    state = json.loads(state_bytes)
    validate_state(state)
    a, _ = read_regular(HTML, MAX_UI, mode=None)
    backup, _ = read_regular(BACKUP_A, MAX_UI, mode=0o600)
    staged_d, _ = read_regular(D_STAGED, MAX_UI)
    if sha(a) != OLD_A or sha(backup) != OLD_A:
        raise DeployError("protected_A_or_backup_hash_mismatch")
    if sha(staged_d) != OLD_D:
        raise DeployError("staged_D_hash_mismatch")
    if not _service_active():
        raise DeployError("pi_con_not_active")
    status, body = _http("/")
    if status != 200 or b"/static/photo-fullscreen.css" in body:
        raise DeployError("initial_http_page_unexpected")
    if _http("/healthz") != (200, b"ok"):
        raise DeployError("initial_health_not_200")
    _v3_status()
    return state, state_bytes, backup


def _atomic_replace(path: Path, data: bytes, old_meta: os.stat_result) -> None:
    _check_path_chain(path)
    parent = path.parent
    name = f".{path.name}.photo-direct-{secrets.token_hex(8)}"
    fd = os.open(parent / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(parent / name, old_meta.st_uid, old_meta.st_gid)
        os.chmod(parent / name, stat.S_IMODE(old_meta.st_mode))
        current = path.lstat()
        before_sig = (old_meta.st_dev, old_meta.st_ino, old_meta.st_size, old_meta.st_mtime_ns,
                      old_meta.st_ctime_ns, old_meta.st_uid, old_meta.st_gid, old_meta.st_nlink,
                      stat.S_IMODE(old_meta.st_mode))
        current_sig = (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns,
                       current.st_ctime_ns, current.st_uid, current.st_gid, current.st_nlink,
                       stat.S_IMODE(current.st_mode))
        if not stat.S_ISREG(current.st_mode) or stat.S_ISLNK(current.st_mode) or current_sig != before_sig:
            raise DeployError(f"target_changed_before_atomic_replace:{path}")
        os.replace(parent / name, path)
        dirfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        (parent / name).unlink(missing_ok=True)


def _create_css(data: bytes) -> None:
    _check_path_chain(CSS)
    parent = CSS.parent
    temp = parent / f".photo-fullscreen-{secrets.token_hex(8)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, CSS, follow_symlinks=False)
        temp.unlink()
        dirfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(dirfd)
        finally: os.close(dirfd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        temp.unlink(missing_ok=True)
        raise


def _unlink_css_if_pinned() -> bool:
    if not (CSS.exists() or CSS.is_symlink()):
        return False
    parent_fd = os.open(CSS.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    tombstone = f".photo-css-removal-{secrets.token_hex(12)}"
    moved = False
    try:
        os.rename(CSS.name, tombstone, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        moved = True
        data, info = read_regular(CSS.parent / tombstone, 65536, uid=0, gid=0, mode=0o644)
        if sha(data) != CSS_SHA256:
            if not os.path.lexists(CSS):
                os.rename(tombstone, CSS.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                moved = False
            raise DeployError("css_changed_refusing_remove")
        os.unlink(tombstone, dir_fd=parent_fd)
        moved = False
        os.fsync(parent_fd)
        return True
    except BaseException:
        if moved and not os.path.lexists(CSS):
            os.rename(tombstone, CSS.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            moved = False
        raise
    finally:
        if moved:
            # Keep an unexpected file recoverable; never delete it on cleanup.
            pass
        os.close(parent_fd)


def _write_json(path: Path, value: dict[str, Any]) -> None:
    data = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
    temp = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.chown(temp, 0, 0); os.chmod(temp, 0o600); os.replace(temp, path)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(parent_fd)
        finally: os.close(parent_fd)
    finally:
        temp.unlink(missing_ok=True)


def _exception_detail(exc: BaseException, limit: int = 1200) -> str:
    """Keep useful failure text in the root transaction record, one line only."""
    detail = str(exc) or "<empty exception message>"
    detail = "".join(ch if ch.isprintable() else " " for ch in detail)
    return detail[:limit]


def _record_apply_failure(tx: dict[str, Any], stage: str, exc: BaseException) -> None:
    tx["failure"] = type(exc).__name__
    tx["failure_stage"] = stage
    tx["failure_detail"] = _exception_detail(exc)


def _record_rollback_failure(tx: dict[str, Any], stage: str, exc: BaseException) -> None:
    tx["rollback_failure"] = type(exc).__name__
    tx["rollback_failure_stage"] = stage
    tx["rollback_failure_detail"] = _exception_detail(exc)


def _restore_transaction(txdir: Path, tx: dict[str, Any], *, restart: bool) -> None:
    stage = ["begin_restore"]
    try:
        _restore_tx(txdir, tx, restart=restart, failure_stage=stage)
    except BaseException as exc:
        tx["status"] = "rollback_failed"
        _record_rollback_failure(tx, stage[0], exc)
        try:
            _write_json(txdir / "transaction.json", tx)
        except BaseException as record_exc:
            raise DeployError(
                f"rollback_failed:transaction={tx.get('transaction_id', txdir.name[4:])}:"
                f"rollback_stage={stage[0]}:rollback={type(exc).__name__}:{_exception_detail(exc)}:"
                f"record_failure={_exception_detail(record_exc)}"
            ) from record_exc
        raise DeployError(
            f"rollback_failed:transaction={tx.get('transaction_id', txdir.name[4:])}:"
            f"rollback_stage={stage[0]}:rollback={type(exc).__name__}:{_exception_detail(exc)}"
        ) from exc


def _safe_archive(*, create: bool) -> int:
    if ARCHIVE.exists() or ARCHIVE.is_symlink():
        info = ARCHIVE.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or (info.st_uid, info.st_gid) != (0, 0) or stat.S_IMODE(info.st_mode) != 0o700):
            raise DeployError("photo_archive_metadata_invalid")
    else:
        if not create:
            raise DeployError("photo_archive_absent_no_transaction_to_rollback")
        ARCHIVE.mkdir(mode=0o700, parents=False)
    lock = ARCHIVE / "deploy.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_uid, info.st_gid) != (0, 0)
            or stat.S_IMODE(info.st_mode) != 0o600):
        os.close(fd)
        raise DeployError("photo_archive_lock_metadata_invalid")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _read_transaction(txdir: Path) -> dict[str, Any]:
    info = txdir.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or (info.st_uid, info.st_gid) != (0, 0) or stat.S_IMODE(info.st_mode) != 0o700):
        raise DeployError("photo_transaction_directory_invalid")
    raw, _ = read_regular(txdir / "transaction.json", MAX_SMALL, uid=0, gid=0, mode=0o600)
    tx = json.loads(raw)
    if not isinstance(tx, dict) or tx.get("transaction_id") != txdir.name[4:]:
        raise DeployError("photo_transaction_manifest_invalid")
    return tx


def _verify_v3_unchanged(tx: dict[str, Any]) -> None:
    state_bytes, _ = read_regular(STATE, MAX_SMALL, uid=0, gid=0, mode=0o600)
    journal_bytes, _ = read_regular(JOURNAL, 64 * 1024 * 1024, uid=0, gid=0, mode=0o600)
    if sha(state_bytes) != tx.get("state_sha256") or sha(journal_bytes) != tx.get("journal_sha256"):
        raise DeployError("v3_state_or_journal_changed")
    validate_state(json.loads(state_bytes))
    _v3_status()


def _restore_tx(txdir: Path, tx: dict[str, Any], *, restart: bool,
                failure_stage: list[str] | None = None) -> None:
    def mark(stage: str) -> None:
        if failure_stage is not None:
            failure_stage[:] = [stage]

    mark("read_and_verify_ui_snapshot")
    snap = txdir / "ui.py.original"
    original, _ = read_regular(snap, MAX_UI, uid=0, gid=0, mode=0o400)
    if sha(original) != tx.get("original_ui_sha256"):
        raise DeployError("photo_ui_snapshot_hash_mismatch")
    mark("validate_current_ui")
    current, current_meta = read_regular(UI, MAX_UI, uid=tx["ui_uid"], gid=tx["ui_gid"])
    current_sha = sha(current)
    if current_sha not in {tx["original_ui_sha256"], tx["patched_ui_sha256"]}:
        raise DeployError("ui_changed_after_photo_deploy_refusing_restore")
    if stat.S_IMODE(current_meta.st_mode) != tx["ui_mode"]:
        raise DeployError("ui_mode_changed_refusing_restore")
    css_exists = CSS.exists() or CSS.is_symlink()
    if current_sha != tx["original_ui_sha256"]:
        mark("atomically_restore_ui")
        _atomic_replace(UI, original, current_meta)
    css_error: BaseException | None = None
    if css_exists:
        mark("remove_pinned_css")
        try:
            _unlink_css_if_pinned()
        except BaseException as exc:
            css_error = exc
    if restart and (current_sha != tx["original_ui_sha256"] or css_exists):
        mark("restart_pi_con")
        _run(["/usr/bin/systemctl", "restart", "pi-con.service"], 45, phase="rollback_restart_pi_con")
    mark("verify_service_health")
    _wait_for_service_ready()
    mark("verify_page_without_css_reference")
    page_status, page = _http("/")
    if page_status != 200:
        raise DeployError(f"page_http_failed_after_restore:status={page_status}:body_bytes={len(page)}:body_sha256={sha(page)}")
    if b'href="/static/photo-fullscreen.css"' in page:
        raise DeployError("page_still_references_photo_css_after_restore")
    mark("verify_protected_A")
    if sha(read_regular(HTML, MAX_UI)[0]) != OLD_A or sha(read_regular(BACKUP_A, MAX_UI)[0]) != OLD_A:
        raise DeployError("protected_A_changed_during_restore")
    if css_error is not None:
        mark("report_css_cleanup_error")
        raise DeployError(f"css_rollback_refused:{type(css_error).__name__}:{_exception_detail(css_error)}") from css_error
    mark("verify_v3_state_journal_and_guard")
    _verify_v3_unchanged(tx)
    mark("record_rollback_complete")
    tx["status"] = "rolled_back"
    tx["rolled_back_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _write_json(txdir / "transaction.json", tx)


def remote_apply(expected_script_sha: str) -> str:
    if os.geteuid() != 0:
        raise DeployError("remote_worker_must_run_as_root")
    own_script, script_meta = read_regular(Path(__file__), MAX_UI, uid=0, gid=0, mode=0o700)
    if sha(own_script) != expected_script_sha:
        raise DeployError("direct_deployer_hash_mismatch")
    css_data, css_meta = read_regular(PACKAGE / CSS_NAME, 65536, uid=0, gid=0, mode=0o644)
    if sha(css_data) != CSS_SHA256:
        raise DeployError("pinned_css_hash_mismatch")
    state, state_bytes, _backup = _state_and_production()
    ui_data, ui_meta = read_regular(UI, MAX_UI)
    if sha(ui_data) != ORIGINAL_UI_SHA256:
        raise DeployError("ui_source_hash_mismatch")
    if (ui_meta.st_uid, ui_meta.st_gid) not in {(0, 0), (1000, 1000)}:
        raise DeployError(f"ui_owner_unsupported:{ui_meta.st_uid}:{ui_meta.st_gid}")
    ui_mode = stat.S_IMODE(ui_meta.st_mode)
    if ui_mode not in {0o644, 0o775} or (ui_mode == 0o775 and (ui_meta.st_uid, ui_meta.st_gid) != (1000, 1000)):
        raise DeployError(f"ui_mode_unsupported:{ui_mode:04o}")
    journal_before, _ = read_regular(JOURNAL, 64 * 1024 * 1024, uid=0, gid=0, mode=0o600)
    patched = patch_ui(ui_data)
    if sha(patched) == sha(ui_data):
        raise DeployError("ui_patch_no_change")
    if CSS.exists() or CSS.is_symlink():
        raise DeployError("css_target_already_exists")
    lock_fd = _safe_archive(create=True)
    try:
        active = []
        for entry in ARCHIVE.iterdir():
            if entry.name.startswith("txn-"):
                tx = _read_transaction(entry)
                if tx.get("status") in {"prepared", "files_installed", "installed", "rollback_failed"}:
                    active.append(entry)
        if active:
            raise DeployError("existing_photo_transaction_requires_rollback")
        txid = uuid.uuid4().hex
        txdir = ARCHIVE / f"txn-{txid}"
        txdir.mkdir(mode=0o700)
        snap = txdir / "ui.py.original"
        fd = os.open(snap, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "wb") as out:
            out.write(ui_data); out.flush(); os.fsync(out.fileno())
        os.chown(snap, 0, 0); os.chmod(snap, 0o400)
        tx = {"schema": 1, "transaction_id": txid, "status": "prepared",
              "original_ui_sha256": sha(ui_data), "patched_ui_sha256": sha(patched),
              "ui_uid": ui_meta.st_uid, "ui_gid": ui_meta.st_gid, "ui_mode": ui_mode,
              "css_sha256": CSS_SHA256, "state_sha256": sha(state_bytes),
              "journal_sha256": sha(journal_before), "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        _write_json(txdir / "transaction.json", tx)
        changed = False
        restart_attempted = False
        stage = "create_css_file"
        try:
            _create_css(css_data)
            changed = True
            stage = "atomically_replace_ui"
            _atomic_replace(UI, patched, ui_meta)
            stage = "record_files_installed"
            tx["status"] = "files_installed"
            _write_json(txdir / "transaction.json", tx)
            stage = "restart_pi_con"
            restart_attempted = True
            _run(["/usr/bin/systemctl", "restart", "pi-con.service"], 45, phase="apply_restart_pi_con")
            stage = "postcheck"
            _postcheck(tx)
            stage = "record_install_complete"
            tx["status"] = "installed"
            tx["completed_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _write_json(txdir / "transaction.json", tx)
            return txid
        except BaseException as exc:
            rollback_stage = ["begin_restore"]
            try:
                _restore_tx(txdir, tx, restart=restart_attempted, failure_stage=rollback_stage)
            except BaseException as rollback_exc:
                tx["status"] = "rollback_failed"
                _record_apply_failure(tx, stage, exc)
                _record_rollback_failure(tx, rollback_stage[0], rollback_exc)
                try:
                    _write_json(txdir / "transaction.json", tx)
                except BaseException as record_exc:
                    raise DeployError(
                        f"apply_failed_rollback_failed:transaction={txid}:"
                        f"apply_stage={stage}:apply={type(exc).__name__}:{_exception_detail(exc)}:"
                        f"rollback_stage={rollback_stage[0]}:rollback={type(rollback_exc).__name__}:"
                        f"{_exception_detail(rollback_exc)}:record_failure={_exception_detail(record_exc)}"
                    ) from record_exc
                raise DeployError(
                    f"apply_failed_rollback_failed:transaction={txid}:"
                    f"apply_stage={stage}:apply={type(exc).__name__}:{_exception_detail(exc)}:"
                    f"rollback_stage={rollback_stage[0]}:rollback={type(rollback_exc).__name__}:"
                    f"{_exception_detail(rollback_exc)}"
                ) from exc
            raise DeployError(
                f"apply_failed_rolled_back:transaction={txid}:"
                f"apply_stage={stage}:apply={type(exc).__name__}:{_exception_detail(exc)}"
            ) from exc
    finally:
        os.close(lock_fd)


def _postcheck(tx: dict[str, Any]) -> None:
    _wait_for_service_ready()
    page_status, page = _http("/")
    if page_status != 200:
        raise DeployError(f"page_http_failed_after_restart:status={page_status}:body_bytes={len(page)}:body_sha256={sha(page)}")
    if b'href="/static/photo-fullscreen.css"' not in page:
        raise DeployError("css_not_referenced_in_page:status=200")
    css_status, css = _http("/static/photo-fullscreen.css")
    if css_status != 200:
        raise DeployError(f"css_route_http_failed:status={css_status}:body_bytes={len(css)}:body_sha256={sha(css)}")
    if sha(css) != CSS_SHA256:
        raise DeployError(f"css_route_hash_mismatch:actual={sha(css)}:expected={CSS_SHA256}")
    if sha(read_regular(CSS, 65536, uid=0, gid=0, mode=0o644)[0]) != CSS_SHA256:
        raise DeployError("css_file_hash_or_metadata_failed")
    health_status, health_body = _http("/healthz")
    if health_status != 200 or health_body != b"ok":
        raise DeployError(f"health_failed_after_restart:status={health_status}:body_bytes={len(health_body)}:body_sha256={sha(health_body)}")
    if sha(read_regular(HTML, MAX_UI)[0]) != OLD_A or sha(read_regular(BACKUP_A, MAX_UI)[0]) != OLD_A:
        raise DeployError("protected_A_changed_after_restart")
    if sha(read_regular(UI, MAX_UI, uid=tx["ui_uid"], gid=tx["ui_gid"], mode=tx["ui_mode"])[0]) != tx["patched_ui_sha256"]:
        raise DeployError("patched_ui_hash_or_metadata_failed")
    state, _ = read_regular(STATE, MAX_SMALL, uid=0, gid=0, mode=0o600)
    journal, _ = read_regular(JOURNAL, 64 * 1024 * 1024, uid=0, gid=0, mode=0o600)
    if sha(state) != tx["state_sha256"] or sha(journal) != tx["journal_sha256"]:
        raise DeployError("v3_state_or_journal_changed")
    _v3_status()


def remote_rollback(expected_script_sha: str) -> str:
    if os.geteuid() != 0:
        raise DeployError("remote_worker_must_run_as_root")
    script, _ = read_regular(Path(__file__), MAX_UI, uid=0, gid=0, mode=0o700)
    if sha(script) != expected_script_sha:
        raise DeployError("direct_deployer_hash_mismatch")
    lock_fd = _safe_archive(create=False)
    try:
        candidates = []
        for entry in ARCHIVE.iterdir():
            if entry.name.startswith("txn-"):
                tx = _read_transaction(entry)
                if tx.get("status") in {"prepared", "files_installed", "installed", "rollback_failed"}:
                    candidates.append((entry, tx))
        if len(candidates) != 1:
            raise DeployError(f"rollback_transaction_not_unique:{len(candidates)}")
        txdir, tx = candidates[0]
        if tx.get("css_sha256") != CSS_SHA256:
            raise DeployError("rollback_css_pin_mismatch")
        _restore_transaction(txdir, tx, restart=True)
        return tx["transaction_id"]
    finally:
        os.close(lock_fd)


def _local_package() -> tuple[str, str, str]:
    script = Path(__file__).resolve()
    css = PACKAGE / CSS_NAME
    for path in (script, css):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_nlink != 1:
            raise DeployError(f"local_payload_metadata_invalid:{path}")
    script_bytes = script.read_bytes()
    css_bytes = css.read_bytes()
    script_sha, css_sha = sha(script_bytes), sha(css_bytes)
    if css_sha != CSS_SHA256:
        raise DeployError("local_css_hash_mismatch")
    package_id = sha((script_sha + css_sha).encode())
    return script_sha, css_sha, package_id


def _local_execute(action: str) -> int:
    script_sha, css_sha, package_id = _local_package()
    user_stage = f"/tmp/picon-photo-direct-{package_id}"
    root_stage = f"/root/picon-photo-direct-{package_id}"
    remote_script = f"{root_stage}/deploy_photo_css_direct.py"
    control_dir = Path(tempfile.mkdtemp(prefix="picon-photo-direct-ssh."))
    os.chmod(control_dir, 0o700)
    control_path = str(control_dir / "%C")
    ssh_base = ["ssh", "-i", SSH_KEY, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", "ConnectTimeout=10",
                "-o", "ConnectionAttempts=1", "-o", "PreferredAuthentications=publickey",
                "-o", "ControlMaster=auto", "-o", "ControlPersist=300", "-o", f"ControlPath={control_path}"]
    try:
        _run(ssh_base + ["-MNf", HOST], 30, phase="ssh_control_master_start")
        stage_setup = ("set -eu; p=$1; u=$(id -u); g=$(id -g); "
                       "if [ -L \"$p\" ]; then echo stage_symlink >&2; exit 1; fi; "
                       "if [ ! -e \"$p\" ]; then umask 077; mkdir -m 0700 -- \"$p\"; fi; "
                       "[ \"$(stat -c '%F|%u:%g:%a' -- \"$p\")\" = \"directory|$u:$g:700\" ] || exit 1")
        stage_check = ("set -eu; p=$1; u=$(id -u); g=$(id -g); "
                       "sh=$2; ch=$3; "
                       "expected=$(printf '%s\\n' deploy_photo_css_direct.py photo-fullscreen.css | LC_ALL=C sort); "
                       "actual=$(find \"$p\" -mindepth 1 -maxdepth 1 -printf '%f\\n' | LC_ALL=C sort); "
                       "if [ -z \"$actual\" ]; then echo NEED_UPLOAD; exit 0; fi; "
                       "[ \"$actual\" = \"$expected\" ] || { echo stage_inventory_mismatch >&2; exit 1; }; "
                       "for f in deploy_photo_css_direct.py photo-fullscreen.css; do "
                       "[ -f \"$p/$f\" ] && [ ! -L \"$p/$f\" ] || exit 1; "
                       "[ \"$(stat -c '%u:%g:%h' -- \"$p/$f\")\" = \"$u:$g:1\" ] || exit 1; done; "
                       "[ \"$(sha256sum \"$p/deploy_photo_css_direct.py\" | cut -d' ' -f1)\" = \"$sh\" ] || exit 1; "
                       "[ \"$(sha256sum \"$p/photo-fullscreen.css\" | cut -d' ' -f1)\" = \"$ch\" ] || exit 1; echo COMPLETE")
        stage_result = _stage_probe(ssh_base + [HOST, "bash -lc " + shlex.quote(stage_setup + "; " + stage_check + "") +
                                               " bash " + shlex.quote(user_stage) + " " + shlex.quote(script_sha) + " " + shlex.quote(css_sha)],
                                    20, phase="user_stage_probe")

        def upload_user_stage() -> None:
            for name in (Path(__file__).name, CSS_NAME):
                remote = f"{HOST}:{user_stage}/{name}"
                _run(["scp", "-i", SSH_KEY, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                      "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", f"ControlPath={control_path}",
                      str(PACKAGE / name), remote], 30, phase=f"scp_user_stage_{name}")

        def verify_user_stage() -> subprocess.CompletedProcess[str]:
            return _stage_probe(ssh_base + [HOST, "bash -lc " + shlex.quote(stage_check) +
                                            " bash " + shlex.quote(user_stage) + " " + shlex.quote(script_sha) + " " + shlex.quote(css_sha)],
                                 20, phase="user_stage_verify")

        _finish_user_stage(stage_result, verify_user_stage, upload_user_stage)
        remote_setup = (
            "set -eu; s=$1; r=$2; sh=$3; ch=$4; u=$(id -u); g=$(id -g); "
            "[ \"$(stat -c '%u:%g:%a' -- \"$s\")\" = \"$u:$g:700\" ] || exit 1; "
            "[ \"$(sha256sum \"$s/deploy_photo_css_direct.py\" | cut -d' ' -f1)\" = \"$sh\" ] || exit 1; "
            "[ \"$(sha256sum \"$s/photo-fullscreen.css\" | cut -d' ' -f1)\" = \"$ch\" ] || exit 1; "
            "if sudo -n test -L \"$r\"; then exit 1; fi; "
            "if sudo -n test -e \"$r\"; then [ \"$(sudo -n stat -c '%u:%g:%a' -- \"$r\")\" = 0:0:700 ] || exit 1; "
            "else sudo -n mkdir -m 0700 -- \"$r\"; fi; "
            "for f in deploy_photo_css_direct.py photo-fullscreen.css; do "
            "m=644; [ \"$f\" = deploy_photo_css_direct.py ] && m=700; "
            "if sudo -n test -L \"$r/$f\"; then echo root_stage_file_symlink >&2; exit 1; fi; "
            "if sudo -n test -e \"$r/$f\"; then "
            "[ \"$(sudo -n stat -c '%F|%u:%g:%a:%h' -- \"$r/$f\")\" = \"regular file|0:0:$m:1\" ] || exit 1; "
            "else sudo -n install -o root -g root -m \"$m\" -- \"$s/$f\" \"$r/$f\"; fi; done; "
            "expected_root=$(printf '%s\\n' deploy_photo_css_direct.py photo-fullscreen.css | LC_ALL=C sort); "
            "actual_root=$(sudo -n find \"$r\" -mindepth 1 -maxdepth 1 -printf '%f\\n' | LC_ALL=C sort); "
            "[ \"$actual_root\" = \"$expected_root\" ] || { echo root_stage_inventory_mismatch >&2; exit 1; }; "
            "[ \"$(sudo -n sha256sum \"$r/deploy_photo_css_direct.py\" | cut -d' ' -f1)\" = \"$sh\" ] || exit 1; "
            "[ \"$(sudo -n sha256sum \"$r/photo-fullscreen.css\" | cut -d' ' -f1)\" = \"$ch\" ] || exit 1; "
            "sudo -n /usr/bin/python3 -I \"$r/deploy_photo_css_direct.py\" --remote-worker \"$5\" --script-sha \"$sh\"")
        # Use fixed arguments only; package paths are derived from locally computed hashes.
        remote_command = ("bash -lc " + shlex.quote(remote_setup) + " bash " + shlex.quote(user_stage)
                          + " " + shlex.quote(root_stage) + " " + shlex.quote(script_sha)
                          + " " + shlex.quote(css_sha) + " " + shlex.quote(action))
        result = _run(ssh_base + [HOST, remote_command], 120, phase=f"ssh_remote_worker_{action}")
        sys.stdout.write(result.stdout)
        return 0
    finally:
        subprocess.run(ssh_base + ["-O", "exit", HOST], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False)
        shutil.rmtree(control_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--apply", action="store_true", help="apply CSS overlay transaction")
    group.add_argument("--rollback", action="store_true", help="restore the unique photo transaction")
    group.add_argument("--diagnose", action="store_true", help="run read-only local and remote pre-transaction diagnostics")
    group.add_argument("--remote-worker", choices=("apply", "rollback"), help=argparse.SUPPRESS)
    parser.add_argument("--script-sha", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.diagnose:
            return _diagnose_read_only()
        if args.remote_worker:
            if not args.script_sha or not re.fullmatch(r"[0-9a-f]{64}", args.script_sha):
                raise DeployError("script_sha_required")
            if args.remote_worker == "apply":
                txid = remote_apply(args.script_sha)
                print(f"PHOTO_CSS_DIRECT=INSTALLED transaction={txid} css_sha256={CSS_SHA256}")
            else:
                txid = remote_rollback(args.script_sha)
                print(f"PHOTO_CSS_DIRECT=ROLLED_BACK transaction={txid}")
            return 0
        _local_execute("apply" if args.apply else "rollback")
        print("PHOTO_CSS_DIRECT=REMOTE_COMMAND_COMPLETED; verify the reported postcheck")
        return 0
    except (DeployError, OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as exc:
        print(f"PHOTO_CSS_DIRECT=BLOCKED reason={exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
