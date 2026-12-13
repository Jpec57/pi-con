from __future__ import annotations

import importlib.util
import ast
import hashlib
import json
import os
import subprocess
import tempfile
import contextlib
import io
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("picon_photo_css_direct", HERE / "deploy_photo_css_direct.py")
assert SPEC and SPEC.loader
direct = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(direct)


BASE_UI = '''from importlib.resources import files
import json
import logging
import re

logger = logging.getLogger(__name__)
MODEL_PATTERN = re.compile(r"[A-Za-z0-9_\\-.:/]{0,80}")

class UiServer:
    def __init__(self):
        page = files("pi_con").joinpath("static/index.html").read_text(encoding="utf-8")
        literal = json.dumps("wake")
        self.page = page.replace("wake", literal).encode()

class Handler:
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send(200, "text/plain", b"ok")
        elif path == "/static/hls.min.js":
            self._send(200, "text/javascript", b"hls")
'''


class DirectPhotoDeploymentTests(unittest.TestCase):
    def test_readonly_diagnostic_script_compiles_and_contains_only_read_checks(self):
        script_sha = "a" * 64
        package_id = hashlib.sha256((script_sha + direct.CSS_SHA256).encode()).hexdigest()
        payload = direct._readonly_remote_diagnostic(script_sha, package_id)
        compile(payload, "readonly-remote-diagnostic.py", "exec")
        for token in ("DIAGNOSTIC_MODE=READ_ONLY", "state_fields", "ui_patch_anchors",
                      "boot_guard_properties", "transaction_status:", "no_active_archive_lock",
                      "root_stage_existing_file_guard:", "CHECK="):
            self.assertIn(token, payload)
        tree = ast.parse(payload)
        constants = next(ast.literal_eval(node.value) for node in tree.body
                         if isinstance(node, ast.Assign)
                         and any(isinstance(target, ast.Name) and target.id == "C" for target in node.targets))
        self.assertEqual(tuple(constants["PATCH_ANCHORS"]), direct._patch_anchor_texts())
        self.assertEqual(constants["ORIGINAL_UI_SHA256"],
                         "a9cb430f575b9c70c0248e031c3cf3439ca4e32f5d04adf911e58f9a5c864606")
        self.assertIn('expected_mode=format(0o700 if fn.endswith(".py") else 0o644,"o")', payload)
        for forbidden in ("os.mkdir(", "os.unlink(", "os.chmod(", "os.replace(",
                          "systemctl\",\"restart", "--apply", "--rollback"):
            self.assertNotIn(forbidden, payload)

    def test_staging_diagnostic_reports_value_error_with_stage_label(self):
        script_sha = "b" * 64
        package_id = hashlib.sha256((script_sha + direct.CSS_SHA256).encode()).hexdigest()
        payload = direct._readonly_remote_diagnostic(script_sha, package_id)
        tree = ast.parse(payload)
        names = {"emit", "safe_path", "file"}
        helpers = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        namespace = {"os": os, "stat": __import__("stat"), "hashlib": hashlib, "failures": []}
        code = ast.Module(body=helpers, type_ignores=[])
        ast.fix_missing_locations(code)
        compile(code, "readonly-stage-helpers.py", "exec")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            exec(compile(code, "readonly-stage-helpers.py", "exec"), namespace)
            result = namespace["file"]("stage_file:test", "\0invalid", 1024)
        self.assertEqual(result, (None, None))
        self.assertIn("CHECK=stage_file:test RESULT=FAIL DETAIL=ValueError:", output.getvalue())

    def test_readonly_diagnostic_reports_each_ssh_phase_and_passes_stdin_probe(self):
        master = subprocess.CompletedProcess(["ssh"], 0, "", "")
        remote = subprocess.CompletedProcess(["ssh"], 2,
                                             "CHECK=state_fields RESULT=FAIL DETAIL=phase-name\\nREAD_ONLY_PREFLIGHT=FAIL",
                                             "diagnostic stderr")
        close = subprocess.CompletedProcess(["ssh"], 0, "", "")
        with patch.object(direct, "_local_package", return_value=("a" * 64, direct.CSS_SHA256, "pkgid")), \
             patch.object(direct.tempfile, "mkdtemp", return_value="/tmp/picon-photo-diagnose-test"), \
             patch.object(direct.os, "chmod"), patch.object(direct.subprocess, "run", side_effect=[master, remote, close]) as run, \
             patch.object(direct.shutil, "rmtree"), contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = direct._diagnose_read_only()
        self.assertEqual(rc, 2)
        calls = run.call_args_list
        self.assertIn("-MNf", calls[0].args[0])
        self.assertEqual(calls[0].kwargs.get("input"), None)
        self.assertIn("sudo -n /usr/bin/python3 -I -", calls[1].args[0])
        self.assertIn("DIAGNOSTIC_MODE=READ_ONLY", calls[1].kwargs["input"])
        self.assertNotIn("--apply", calls[1].args[0])
        self.assertNotIn("--rollback", calls[1].args[0])
        self.assertIn("SSH_STEP=control_master_start rc=0", stdout.getvalue())
        self.assertIn("SSH_DIAGNOSTIC phase=readonly_preflight rc=2", stdout.getvalue())
        self.assertIn("SSH_STDOUT=", stdout.getvalue())
        self.assertIn("SSH_STDERR=diagnostic stderr", stdout.getvalue())

    def test_readonly_diagnostic_surfaces_silent_control_master_failure(self):
        failure = subprocess.CompletedProcess(["ssh"], 1, "", "")
        close = subprocess.CompletedProcess(["ssh"], 0, "", "")
        with patch.object(direct, "_local_package", return_value=("a" * 64, direct.CSS_SHA256, "pkgid")), \
             patch.object(direct.tempfile, "mkdtemp", return_value="/tmp/picon-photo-diagnose-test"), \
             patch.object(direct.os, "chmod"), patch.object(direct.subprocess, "run", side_effect=[failure, close]) as run, \
             patch.object(direct.shutil, "rmtree"), contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = direct._diagnose_read_only()
        self.assertEqual(rc, 1)
        self.assertEqual(run.call_count, 2)  # failed master start, then master close; no remote command
        self.assertIn("SSH_STEP=control_master_start rc=1", stdout.getvalue())
        self.assertIn("SSH_STEP_STDOUT=<empty>", stdout.getvalue())
        self.assertIn("SSH_STEP_STDERR=<empty>", stdout.getvalue())
        self.assertIn("READ_ONLY_DIAGNOSTIC=SSH_BLOCKED", stdout.getvalue())

    def test_gnu_stat_mode_format_matches_root_stage_guard_tokens(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"payload")
            f.flush()
            os.chmod(f.name, 0o700)
            actual = subprocess.run(["/usr/bin/stat", "-c", "%F|%u:%g:%a:%h", f.name],
                                    text=True, capture_output=True, check=True).stdout.strip()
            actual_mode = subprocess.run(["/usr/bin/stat", "-c", "%a", f.name],
                                         text=True, capture_output=True, check=True).stdout.strip()
        # GNU stat %a emits an unpadded mode. The deployer's shell and Python
        # diagnostic now use the same representation.
        self.assertRegex(actual, r"^regular file\|\d+:\d+:700:1$")
        self.assertEqual(actual_mode, "700")
        self.assertEqual(actual_mode, direct._stat_mode_token(0o700))
        self.assertIn('"m=644; [ \\"$f\\" = deploy_photo_css_direct.py ] && m=700; "',
                      (HERE / "deploy_photo_css_direct.py").read_text())

    def test_remote_preflight_and_patchers_share_exact_anchors_and_line_endings(self):
        fixture = HERE / "tests/fixtures/ui-production-a9cb430f.py"
        source = fixture.read_bytes()
        self.assertEqual(hashlib.sha256(source).hexdigest(), direct.ORIGINAL_UI_SHA256)
        normalized, had_crlf = direct._normalized_ui_text(source)
        self.assertTrue(had_crlf)
        self.assertEqual([normalized.count(a) for a in direct._patch_anchor_texts()], [1, 1, 1])
        patched = direct.patch_ui(source)
        self.assertIn(b"\r\n", patched)
        self.assertNotIn(b"\n", patched.replace(b"\r\n", b""))
        mixed = source.replace(b"\r\n", b"\n", 1)
        with self.assertRaisesRegex(direct.DeployError, "mixed_line_endings"):
            direct._normalized_ui_text(mixed)
        with self.assertRaisesRegex(direct.DeployError, "mixed_line_endings"):
            direct.patch_ui(mixed)

    def test_service_readiness_retries_transient_http_failure_then_passes(self):
        active = subprocess.CompletedProcess(["systemctl"], 0, "ActiveState=active\nSubState=running\n", "")
        with patch.object(direct, "_run", return_value=active), \
             patch.object(direct, "_http", side_effect=[direct.DeployError("http_unavailable:/healthz:URLError:refused"),
                                                         (200, b"ok")]) as http:
            direct._wait_for_service_ready(timeout=1, interval=0.001)
        self.assertEqual(http.call_count, 2)

    def test_service_readiness_reports_persistent_503_after_bounded_wait(self):
        active = subprocess.CompletedProcess(["systemctl"], 0, "ActiveState=active\n", "")
        with patch.object(direct, "_run", return_value=active), \
             patch.object(direct, "_http", return_value=(503, b"starting")):
            with self.assertRaisesRegex(direct.DeployError, "pi_con_readiness_timeout:.*healthz_http_status=503"):
                direct._wait_for_service_ready(timeout=0, interval=0)

    def test_service_readiness_does_not_retry_real_health_endpoint_404(self):
        active = subprocess.CompletedProcess(["systemctl"], 0, "ActiveState=active\n", "")
        with patch.object(direct, "_run", return_value=active), \
             patch.object(direct, "_http", return_value=(404, b"not found")) as http:
            with self.assertRaisesRegex(direct.DeployError, "healthz_unexpected_http_status:404"):
                direct._wait_for_service_ready(timeout=10, interval=0.001)
        http.assert_called_once_with("/healthz")

    def test_need_upload_status_is_a_transfer_signal_then_requires_complete_recheck(self):
        sentinel = subprocess.CompletedProcess(["ssh"], 1, "NEED_UPLOAD\n", "")
        complete = subprocess.CompletedProcess(["ssh"], 0, "COMPLETE\n", "")
        uploaded = []
        probes = []

        def verify():
            probes.append("verify")
            return complete

        with patch.object(direct.subprocess, "run", return_value=sentinel):
            initial = direct._stage_probe(["ssh", "host", "probe"])
        direct._finish_user_stage(initial, verify, lambda: uploaded.append("payload"))
        self.assertEqual(uploaded, ["payload"])
        self.assertEqual(probes, ["verify"])

    def test_need_upload_does_not_hide_unrelated_ssh_failure(self):
        failure = subprocess.CompletedProcess(["ssh"], 1, "permission denied\n", "")
        with patch.object(direct.subprocess, "run", return_value=failure):
            with self.assertRaisesRegex(direct.DeployError, "command_failed:ssh:phase=user_stage_probe:rc=1"):
                direct._stage_probe(["ssh", "host", "command"])

    def test_command_failure_reports_empty_stdout_and_stderr_explicitly(self):
        failure = subprocess.CompletedProcess(["ssh"], 1, "", "")
        with patch.object(direct.subprocess, "run", return_value=failure):
            with self.assertRaisesRegex(
                direct.DeployError,
                r"command_failed:ssh:phase=ssh_remote_worker_apply:rc=1:stdout=<empty>:stderr=<empty>",
            ):
                direct._run(["ssh", "host", "fixed-command"], phase="ssh_remote_worker_apply")

    def test_command_failure_preserves_both_streams_and_redacts_secret_fields(self):
        failure = subprocess.CompletedProcess(
            ["ssh"], 1, "remote stage failed token=abc123\n", "remote stderr detail\n"
        )
        with patch.object(direct.subprocess, "run", return_value=failure):
            with self.assertRaises(direct.DeployError) as raised:
                direct._run(["ssh", "host", "fixed-command"], phase="ssh_remote_worker_apply")
        message = str(raised.exception)
        self.assertIn("stdout=remote stage failed token=<redacted>", message)
        self.assertIn("stderr=remote stderr detail", message)
        self.assertNotIn("abc123", message)

    def test_upload_signal_is_not_success_without_verified_post_upload_inventory(self):
        sentinel = subprocess.CompletedProcess(["ssh"], 1, "NEED_UPLOAD\n", "")
        failed_recheck = subprocess.CompletedProcess(["ssh"], 1, "hash_mismatch\n", "")
        uploaded = []
        with self.assertRaisesRegex(direct.DeployError, "user_stage_not_verified"):
            direct._finish_user_stage(sentinel, lambda: failed_recheck,
                                      lambda: uploaded.append("payload"))
        self.assertEqual(uploaded, ["payload"])

    def test_apply_and_rollback_failure_records_keep_stage_and_exception_text(self):
        tx = {}
        apply_exc = direct.DeployError("css_route_or_hash_failed")
        rollback_exc = direct.DeployError("command_failed:systemctl:phase=rollback_restart_pi_con:rc=1:restart failed")
        direct._record_apply_failure(tx, "postcheck", apply_exc)
        direct._record_rollback_failure(tx, "restart_pi_con", rollback_exc)
        self.assertEqual(tx["failure"], "DeployError")
        self.assertEqual(tx["failure_stage"], "postcheck")
        self.assertEqual(tx["failure_detail"], "css_route_or_hash_failed")
        self.assertEqual(tx["rollback_failure"], "DeployError")
        self.assertEqual(tx["rollback_failure_stage"], "restart_pi_con")
        self.assertIn("restart failed", tx["rollback_failure_detail"])

    def test_explicit_rollback_persists_stage_and_detail_when_restore_fails(self):
        tx = {"transaction_id": "rollback-test", "status": "rollback_failed"}
        with patch.object(direct, "_restore_tx", side_effect=direct.DeployError("health_failed_after_restore")), \
             patch.object(direct, "_write_json") as write:
            with self.assertRaisesRegex(direct.DeployError,
                                        "rollback_stage=begin_restore:rollback=DeployError:health_failed_after_restore"):
                direct._restore_transaction(Path("/unused/txn-rollback-test"), tx, restart=True)
        self.assertEqual(tx["rollback_failure_stage"], "begin_restore")
        self.assertEqual(tx["rollback_failure_detail"], "health_failed_after_restore")
        write.assert_called_once()

    def test_restore_failure_identifies_the_step_without_losing_message(self):
        stage = []
        with patch.object(direct, "read_regular",
                          side_effect=direct.DeployError("snapshot permission mismatch")):
            with self.assertRaisesRegex(direct.DeployError, "snapshot permission mismatch"):
                direct._restore_tx(Path("/unused/txn"), {}, restart=False, failure_stage=stage)
        self.assertEqual(stage, ["read_and_verify_ui_snapshot"])

    def test_postcheck_passes_only_when_all_service_http_file_and_v3_checks_pass(self):
        css = (HERE / direct.CSS_NAME).read_bytes()
        patched_ui, state, journal, html_a = b"patched-ui", b"state", b"journal", b"protected-A"
        payloads = {
            direct.CSS: css,
            direct.HTML: html_a,
            direct.BACKUP_A: html_a,
            direct.UI: patched_ui,
            direct.STATE: state,
            direct.JOURNAL: journal,
        }
        tx = {
            "ui_uid": 1000, "ui_gid": 1000, "ui_mode": 0o644,
            "patched_ui_sha256": direct.sha(patched_ui),
            "state_sha256": direct.sha(state), "journal_sha256": direct.sha(journal),
        }

        def fake_read(path, *_args, **_kwargs):
            return payloads[Path(path)], None

        def fake_sha(data):
            return direct.OLD_A if data == html_a else hashlib.sha256(data).hexdigest()

        def fake_http(path):
            if path == "/":
                return 200, b'<html><head><link href="/static/photo-fullscreen.css"></head></html>'
            if path == "/static/photo-fullscreen.css":
                return 200, css
            if path == "/healthz":
                return 200, b"ok"
            raise AssertionError(path)

        with patch.object(direct, "_wait_for_service_ready") as ready, \
             patch.object(direct, "_http", side_effect=fake_http), \
             patch.object(direct, "read_regular", side_effect=fake_read), \
             patch.object(direct, "sha", side_effect=fake_sha), \
             patch.object(direct, "_v3_status") as v3:
            direct._postcheck(tx)
            ready.assert_called_once_with()
            v3.assert_called_once_with()

        with patch.object(direct, "_wait_for_service_ready"), \
             patch.object(direct, "_http", side_effect=lambda path: (200, b"no stylesheet") if path == "/" else (200, b"ok")):
            with self.assertRaisesRegex(direct.DeployError, "css_not_referenced_in_page"):
                direct._postcheck(tx)

    def test_restore_transaction_returns_ui_to_original_and_verifies_health(self):
        original, patched = b"original ui bytes", b"patched ui bytes"
        with tempfile.TemporaryDirectory(prefix="photo-rollback-test-") as temp:
            root = Path(temp)
            ui = root / "site" / "ui.py"
            ui.parent.mkdir()
            ui.write_bytes(patched)
            ui.chmod(0o644)
            html = root / "site" / "index.html"
            backup = root / "state" / "backup-A" / "index.html"
            backup.parent.mkdir(parents=True)
            html.write_bytes(b"expected A html")
            backup.write_bytes(b"expected A html")
            txdir = root / "archive" / "txn-test"
            txdir.mkdir(parents=True)
            snapshot = txdir / "ui.py.original"
            snapshot.write_bytes(original)
            snapshot.chmod(0o400)
            tx = {
                "transaction_id": "test", "status": "rollback_failed",
                "original_ui_sha256": hashlib.sha256(original).hexdigest(),
                "patched_ui_sha256": hashlib.sha256(patched).hexdigest(),
                "ui_uid": os.getuid(), "ui_gid": os.getgid(), "ui_mode": 0o644,
            }
            real_read = direct.read_regular
            real_sha = direct.sha

            def read_for_local_restore(path, limit, *, uid=None, gid=None, mode=None):
                path = Path(path)
                if path == snapshot:
                    # Exercise file type, link-count, size and mode checks; root
                    # ownership is represented by the real production check.
                    return real_read(path, limit, uid=os.getuid(), gid=os.getgid(), mode=mode)
                return real_read(path, limit, uid=uid, gid=gid, mode=mode)

            def sha_for_local_restore(data):
                if data == b"expected A html":
                    return direct.OLD_A
                return real_sha(data)

            def http(path):
                return (200, b"ok") if path == "/healthz" else (200, b"<html>A</html>")

            with patch.object(direct, "UI", ui), patch.object(direct, "HTML", html), \
                 patch.object(direct, "BACKUP_A", backup), patch.object(direct, "CSS", root / "site" / "photo-fullscreen.css"), \
                 patch.object(direct, "read_regular", side_effect=read_for_local_restore), \
                 patch.object(direct, "sha", side_effect=sha_for_local_restore), \
                 patch.object(direct, "_wait_for_service_ready") as ready, \
                 patch.object(direct, "_http", side_effect=http), \
                 patch.object(direct, "_verify_v3_unchanged"), \
                 patch.object(direct, "_run") as run, patch.object(direct, "_write_json") as write:
                stage = []
                direct._restore_tx(txdir, tx, restart=True, failure_stage=stage)

            self.assertEqual(ui.read_bytes(), original)
            self.assertEqual(tx["status"], "rolled_back")
            self.assertEqual(stage, ["record_rollback_complete"])
            run.assert_called_once()
            ready.assert_called_once_with()
            write.assert_called_once()

    def test_rollback_of_already_restored_production_is_read_only_until_commit(self):
        original_ui = b"original production ui"
        original_a = b"protected historical A"
        journal_bytes = b'{"event":"prior-v3-operation"}\n'

        with tempfile.TemporaryDirectory(prefix="photo-already-restored-") as temp:
            root = Path(temp)
            ui = root / "site" / "ui.py"
            ui.parent.mkdir()
            ui.write_bytes(original_ui)
            ui.chmod(0o644)
            html = root / "site" / "index.html"
            html.write_bytes(original_a)
            backup = root / "state" / "backup-A" / "index.html"
            backup.parent.mkdir(parents=True)
            backup.write_bytes(original_a)
            state = {
                "schema": 1, "active": False, "phase": "restored_a",
                "target": str(html), "backup": str(backup),
                "a_sha256": direct.OLD_A, "d_sha256": direct.OLD_D,
            }
            state_bytes = (json.dumps(state, sort_keys=True, indent=2) + "\n").encode()
            state_path = root / "state" / "state.json"
            state_path.write_bytes(state_bytes)
            state_path.chmod(0o600)
            journal_path = root / "state" / "operations.jsonl"
            journal_path.write_bytes(journal_bytes)
            journal_path.chmod(0o600)
            txdir = root / "archive" / "txn-571b7b589dbd45528dfc4d561a37f77f"
            txdir.mkdir(parents=True)
            snapshot = txdir / "ui.py.original"
            snapshot.write_bytes(original_ui)
            snapshot.chmod(0o400)
            tx = {
                "transaction_id": "571b7b589dbd45528dfc4d561a37f77f",
                "status": "rollback_failed",
                "original_ui_sha256": hashlib.sha256(original_ui).hexdigest(),
                "patched_ui_sha256": hashlib.sha256(b"patched ui").hexdigest(),
                "ui_uid": os.getuid(), "ui_gid": os.getgid(), "ui_mode": 0o644,
                "css_sha256": direct.CSS_SHA256,
                "state_sha256": hashlib.sha256(state_bytes).hexdigest(),
                "journal_sha256": hashlib.sha256(journal_bytes).hexdigest(),
            }
            real_read = direct.read_regular

            def local_read(path, limit, *, uid=None, gid=None, mode=None):
                return real_read(path, limit, uid=os.getuid(), gid=os.getgid(), mode=mode)

            def fake_sha(data):
                if data == original_a:
                    return direct.OLD_A
                return hashlib.sha256(data).hexdigest()

            def fake_http(path):
                if path == "/healthz":
                    return 200, b"ok"
                return 200, b"<html><head></head><body>A</body></html>"

            with patch.object(direct, "UI", ui), patch.object(direct, "HTML", html), \
                 patch.object(direct, "BACKUP_A", backup), patch.object(direct, "STATE", state_path), \
                 patch.object(direct, "JOURNAL", journal_path), patch.object(direct, "CSS", root / "site" / "photo-fullscreen.css"), \
                 patch.object(direct, "read_regular", side_effect=local_read), \
                 patch.object(direct, "sha", side_effect=fake_sha), \
                 patch.object(direct, "_wait_for_service_ready") as ready, \
                 patch.object(direct, "_http", side_effect=fake_http), \
                 patch.object(direct, "_run") as run, \
                 patch.object(direct, "_atomic_replace") as replace, \
                 patch.object(direct, "_unlink_css_if_pinned") as unlink_css, \
                 patch.object(direct, "_v3_status") as v3, \
                 patch.object(direct, "_write_json") as write:
                failure_stage = []
                direct._restore_tx(txdir, tx, restart=True, failure_stage=failure_stage)

            self.assertEqual(ui.read_bytes(), original_ui)
            self.assertFalse((root / "site" / "photo-fullscreen.css").exists())
            self.assertEqual(tx["status"], "rolled_back")
            self.assertEqual(failure_stage, ["record_rollback_complete"])
            run.assert_not_called()
            ready.assert_called_once_with()
            replace.assert_not_called()
            unlink_css.assert_not_called()
            v3.assert_called_once_with()
            write.assert_called_once()

    def test_v3_mismatch_prevents_restore_completion(self):
        with patch.object(direct, "read_regular", side_effect=[(b"state", None), (b"journal", None)]), \
             patch.object(direct, "sha", side_effect=["bad-state-hash"]), \
             patch.object(direct, "_v3_status") as v3:
            with self.assertRaisesRegex(direct.DeployError, "v3_state_or_journal_changed"):
                direct._verify_v3_unchanged({"state_sha256": "expected", "journal_sha256": "expected"})
        v3.assert_not_called()

    def test_patch_only_adds_pinned_in_memory_css_loader_and_route(self):
        patched = direct.patch_ui(BASE_UI.encode()).decode()
        compile(patched, "patched-ui.py", "exec")
        self.assertIn(f'PHOTO_FULLSCREEN_CSS_SHA256 = "{direct.CSS_SHA256}"', patched)
        self.assertIn('PHOTO_FULLSCREEN_CSS_URL = "/static/photo-fullscreen.css"', patched)
        self.assertIn('href="{PHOTO_FULLSCREEN_CSS_URL}"', patched)
        self.assertIn("self.photo_fullscreen_css = photo_css", patched)
        self.assertIn('self._send(200, "text/css; charset=utf-8", self.server.photo_fullscreen_css)', patched)
        self.assertEqual(patched.count("PHOTO_FULLSCREEN_CSS_SHA256"), 2)

    def test_patch_refuses_ambiguous_or_already_patched_ui(self):
        with self.assertRaisesRegex(direct.DeployError, "page_loader_count=0"):
            direct.patch_ui(BASE_UI.replace('read_text(encoding="utf-8")', "read_text()").encode())
        already = direct.patch_ui(BASE_UI.encode())
        with self.assertRaisesRegex(direct.DeployError, "already_patched_or_ambiguous"):
            direct.patch_ui(already)

    def test_v3_state_matches_guard_optional_restart_pending_semantics(self):
        valid = {"schema": 1, "active": False, "phase": "restored_a", "restart_pending": False,
                 "target": str(direct.HTML), "backup": str(direct.BACKUP_A),
                 "a_sha256": direct.OLD_A, "d_sha256": direct.OLD_D}
        direct.validate_state(valid)
        incomplete = dict(valid)
        incomplete.pop("restart_pending")
        direct.validate_state(incomplete)
        # V3 checks state.get("restart_pending") as a truth value; absent and
        # other falsey values are not a pending restart.
        for falsey in (None, 0, ""):
            direct.validate_state({**valid, "restart_pending": falsey})
        pending = {**valid, "restart_pending": True}
        with self.assertRaisesRegex(direct.DeployError, "restart_pending"):
            direct.validate_state(pending)
        malformed_pending = {**valid, "restart_pending": "true"}
        with self.assertRaisesRegex(direct.DeployError, "restart_pending"):
            direct.validate_state(malformed_pending)
        active = {**valid, "active": True}
        with self.assertRaisesRegex(direct.DeployError, "active"):
            direct.validate_state(active)

    def test_photo_css_is_the_existing_hash_pinned_asset(self):
        css = (HERE / direct.CSS_NAME).read_bytes()
        self.assertEqual(direct.sha(css), direct.CSS_SHA256)
        self.assertIn(b"object-fit: contain", css)

    def test_patch_exact_raspberry_production_ui_copy(self):
        fixture = HERE / "tests/fixtures/ui-production-a9cb430f.py"
        source = fixture.read_bytes()
        self.assertEqual(hashlib.sha256(source).hexdigest(),
                         "a9cb430f575b9c70c0248e031c3cf3439ca4e32f5d04adf911e58f9a5c864606")
        original = source.decode("utf-8")
        normalized = original.replace("\r\n", "\n")
        anchors = (
            'import json\n',
            'MODEL_PATTERN = re.compile(r"[A-Za-z0-9_\\-.:/]{0,80}")\n',
            '        page = files("pi_con").joinpath("static/index.html").read_text(encoding="utf-8")\n',
            '        elif path == "/static/hls.min.js":\n',
        )
        self.assertEqual([normalized.count(anchor) for anchor in anchors], [1, 1, 1, 1])
        self.assertNotIn("PHOTO_FULLSCREEN_CSS_SHA256", normalized)

        patched = direct.patch_ui(source)
        patched_text = patched.decode("utf-8")
        compile(patched, str(fixture), "exec")
        self.assertIn(f'PHOTO_FULLSCREEN_CSS_SHA256 = "{direct.CSS_SHA256}"', patched_text)
        self.assertIn('href="{PHOTO_FULLSCREEN_CSS_URL}"', patched_text)
        self.assertIn('__import__("hashlib").sha256(photo_css).hexdigest()', patched_text)
        self.assertIn('elif path == PHOTO_FULLSCREEN_CSS_URL and self.server.photo_fullscreen_css is not None:',
                      patched_text)
        self.assertIn('elif path == "/static/hls.min.js":', patched_text)
        self.assertEqual(patched_text.count('elif path == "/static/hls.min.js":'), 1)
        # The patcher only inserts at the three unique code anchors; in
        # particular it no longer requires an import line as an insertion point.
        self.assertEqual(patched_text.count("import json\n"), original.count("import json\n"))
        self.assertEqual(patched_text.count("import hashlib\n"), original.count("import hashlib\n"))
        self.assertIn(b"\r\n", patched)
        self.assertNotIn(b"\n", patched.replace(b"\r\n", b""))

        tree = ast.parse(patched_text)
        init_body = next(
            node.body for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "UiServer"
        )
        init_body = next(node.body for node in init_body
                         if isinstance(node, ast.FunctionDef) and node.name == "__init__")
        start = next(i for i, node in enumerate(init_body)
                     if isinstance(node, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "page" for t in node.targets))
        end = next(i for i in range(start, len(init_body))
                   if isinstance(init_body[i], ast.Assign)
                   and any(isinstance(t, ast.Attribute) and t.attr == "photo_fullscreen_css"
                           for t in init_body[i].targets))
        injected = ast.Module(body=init_body[start:end + 1], type_ignores=[])
        ast.fix_missing_locations(injected)
        css = (HERE / direct.CSS_NAME).read_bytes()

        class Resource:
            def __init__(self, path=""):
                self.path = path

            def joinpath(self, name):
                return Resource(name)

            def read_text(self, encoding="utf-8"):
                return "<html><head></head><body>existing page</body></html>"

            def read_bytes(self):
                return css

        namespace = {
            "files": lambda _name: Resource(),
            "PHOTO_FULLSCREEN_CSS_SHA256": direct.CSS_SHA256,
            "PHOTO_FULLSCREEN_CSS_URL": "/static/photo-fullscreen.css",
            "logger": SimpleNamespace(error=lambda *_args: None),
            "self": SimpleNamespace(),
        }
        exec(compile(injected, str(fixture), "exec"), namespace)
        self.assertIn(b'<link rel="stylesheet" href="/static/photo-fullscreen.css">',
                      namespace["page"].encode())
        self.assertEqual(namespace["self"].photo_fullscreen_css, css)


if __name__ == "__main__":
    unittest.main()
