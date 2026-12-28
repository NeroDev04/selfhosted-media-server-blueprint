"""Integration tests for persistent, bounded Scan Guard alert delivery & retries."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import media_sync  # noqa: E402
from toolkit.scan_guard import (  # noqa: E402
    ALERT_RETRY_BASE_SEC,
    MAX_ALERT_RETRIES,
    MAX_SENT_ALERT_KEYS,
    STATUS_HEALTHY,
    STATUS_MANUAL_CONFIRM,
    STATUS_OUTAGE,
    STATUS_STABILIZING,
    _normalize_state,
    default_scan_guard_state,
    evaluate_scan_guard,
    record_scan_guard_alert_result,
)
from toolkit.storage import StorageGuard  # noqa: E402
from toolkit.sync_config import SyncSettings  # noqa: E402


class _WebhookServer:
    def __init__(self, statuses: list[int]) -> None:
        self.statuses = list(statuses)
        self.lock = threading.Lock()
        self.hits: list[dict] = []

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                parsed = None
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except Exception:
                    parsed = {"raw_len": len(raw)}
                with outer.lock:
                    code = outer.statuses.pop(0) if outer.statuses else 204
                    outer.hits.append({"status": code, "payload": parsed})
                self.send_response(code)
                if code == 429:
                    self.send_header("Retry-After", "1")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if code == 429:
                    self.wfile.write(b'{"retry_after": 1}')

            def log_message(self, *_a) -> None:
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/api/webhooks/1/synth-token"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def count(self) -> int:
        with self.lock:
            return len(self.hits)

    def titles(self) -> list[str]:
        with self.lock:
            out: list[str] = []
            for h in self.hits:
                p = h["payload"]
                if isinstance(p, dict) and p.get("title"):
                    out.append(str(p["title"]))
                elif isinstance(p, dict) and isinstance(p.get("embeds"), list) and p["embeds"]:
                    out.append(str(p["embeds"][0].get("title") or ""))
            return out

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)


def _make_runtime(
    *,
    root: Path,
    data_d: Path,
    media_d: Path,
    state_file: Path,
    webhook_url: str,
    stable_cycles: int = 1,
    alerts_enabled: bool = True,
    pause_jf: bool = False,
    apply_mode: bool = True,
    lang: str = "de",
) -> media_sync.MediaSyncRuntime:
    s = SyncSettings(
        data_dir=str(data_d),
        media_dir=str(media_d),
        require_separate_device=False,
        state_file=str(state_file),
        heartbeat_file=str(root / "hb"),
        dry_run=not apply_mode,
        lang=lang,
        enable_scan_guard=True,
        scan_guard_stable_cycles=stable_cycles,
        scan_guard_pause_jellyfin_task=pause_jf,
        scan_guard_alerts_enabled=alerts_enabled,
        notify_webhook_url=webhook_url,
        notify_format="generic",
    )
    return media_sync.MediaSyncRuntime(s, apply=apply_mode)


class _JfTriggers:
    configured = True

    def __init__(self) -> None:
        self.orig = [{"Type": "IntervalTrigger", "IntervalTicks": 1000}]
        self.triggers = list(self.orig)

    def sessions(self):
        return []

    def scheduled_tasks(self):
        return [{"Id": "t1", "Key": "RefreshLibrary", "Triggers": list(self.triggers)}]

    def update_task_triggers(self, _task_id: str, triggers: list) -> bool:
        self.triggers = list(triggers)
        return True


class ScanGuardAlertRetryTests(unittest.TestCase):
    def _init_dirs(self, root: Path) -> tuple[Path, Path, Path]:
        data_d = root / "data"
        media_d = root / "media"
        data_d.mkdir()
        media_d.mkdir()
        (data_d / ".mount_ok").write_text("data-v1\n", encoding="utf-8")
        (media_d / ".mount_ok").write_text("media-v1\n", encoding="utf-8")
        return data_d, media_d, root / "state.json"

    def test_outage_http_500_then_204_retries_after_restart_exact_hits_1_2_2_2(self) -> None:
        wh = _WebhookServer([500, 204, 204])
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data_d, media_d, state_file = self._init_dirs(root)
                hit_trace: list[int] = []

                rt1 = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url)
                rt1.run_cycle(force_all=True, now_epoch=100.0)
                self.assertEqual(wh.count(), 0)

                # Remove canary -> HTTP 500 on cycle 1; protection state MUST still block and alert stays pending.
                (media_d / ".mount_ok").unlink()
                sum1 = rt1.run_cycle(force_all=True, now_epoch=170.0)
                hit_trace.append(wh.count())
                self.assertEqual(sum1["scan_guard"]["status"], STATUS_OUTAGE)
                self.assertTrue(sum1["scan_guard"]["blocked"])
                self.assertTrue(any("notify: http_500" in e for e in sum1["errors"]))
                self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
                raw_st = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertNotIn("synth-token", json.dumps(raw_st))
                self.assertEqual(raw_st["scan_guard"]["alerted_outage_key"], "")
                self.assertEqual(raw_st["scan_guard"]["pending_alert"]["key"], "scan_guard:outage:170")

                # Within 60s backoff -> zero duplicate POST.
                rt1.run_cycle(force_all=True, now_epoch=180.0)
                self.assertEqual(wh.count(), 1)

                # Restart daemon at +70s -> retries and receives HTTP 204; marks sent and clears pending_alert.
                rt2 = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url)
                rt2.run_cycle(force_all=True, now_epoch=240.0)
                hit_trace.append(wh.count())
                raw_st2 = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(raw_st2["scan_guard"]["alerted_outage_key"], "scan_guard:outage:170")
                self.assertIsNone(raw_st2["scan_guard"]["pending_alert"])

                # Subsequent outage cycle and another restart send zero duplicates.
                rt2.run_cycle(force_all=True, now_epoch=310.0)
                hit_trace.append(wh.count())
                rt3 = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url)
                rt3.run_cycle(force_all=True, now_epoch=380.0)
                hit_trace.append(wh.count())

                self.assertEqual(hit_trace, [1, 2, 2, 2])
                self.assertEqual(wh.titles(), ["Speicherausfall — Scan-Schutz aktiv"] * 2)
        finally:
            wh.close()

    def test_http_429_and_network_error_retry_and_exhaustion_bound(self) -> None:
        wh = _WebhookServer([429, 204])
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data_d, media_d, state_file = self._init_dirs(root)
                rt = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url)
                rt.run_cycle(force_all=True, now_epoch=100.0)
                (media_d / ".mount_ok").unlink()

                # Attempt 1: HTTP 429 -> stays pending, alerted_outage_key empty.
                s1 = rt.run_cycle(force_all=True, now_epoch=170.0)
                self.assertEqual(wh.count(), 1)
                self.assertTrue(any("notify: http_429" in e for e in s1["errors"]))
                self.assertEqual(rt._scan_guard_state["alerted_outage_key"], "")

                # Attempt 2 (+70s): advance monotonic clock past 1s 429 cooldown, simulate network error -> backoff = 120s.
                with mock.patch("toolkit.notify.time.monotonic", return_value=rt.notifier._cooldown_until + 5.0), mock.patch(
                    "toolkit.notify._NO_REDIRECT_NO_PROXY_OPENER.open",
                    side_effect=OSError("network down"),
                ):
                    s2 = rt.run_cycle(force_all=True, now_epoch=240.0)
                self.assertTrue(any("notify: OSError" in e for e in s2["errors"]))
                self.assertEqual(rt._scan_guard_state["pending_alert"]["attempts"], 2)
                self.assertEqual(rt._scan_guard_state["pending_alert"]["next_retry_at"], 360.0)

                # Before 120s backoff expires (+70s = 310 < 360): no send.
                rt.run_cycle(force_all=True, now_epoch=310.0)
                self.assertEqual(wh.count(), 1)

                # At t=360 (past both 120s retry backoff and 1s 429 cooldown): succeeds with HTTP 204.
                with mock.patch("toolkit.notify.time.monotonic", return_value=rt.notifier._cooldown_until + 10.0):
                    rt.run_cycle(force_all=True, now_epoch=360.0)
                self.assertEqual(wh.count(), 2)
                self.assertEqual(rt._scan_guard_state["alerted_outage_key"], "scan_guard:outage:170")
                self.assertIsNone(rt._scan_guard_state["pending_alert"])

                # Exhaustion bound: MAX_ALERT_RETRIES failures stop retrying without falsely marking sent.
                guard = StorageGuard(data_dir=str(data_d), media_dir=str(media_d), require_separate_device=False)
                st = default_scan_guard_state()
                evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=1, apply_actions=True, now=10.0)
                # Note: canary is missing so first evaluate enters outage immediately.
                t = 10.0
                emitted = 1
                for attempt in range(1, MAX_ALERT_RETRIES + 3):
                    record_scan_guard_alert_result(state=st, dedup_key="scan_guard:outage:10", delivered=False)
                    t += 600.0
                    res = evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=1, apply_actions=True, now=t)
                    emitted += len(res["cards"])
                self.assertEqual(emitted, MAX_ALERT_RETRIES)
                self.assertEqual(st["alerted_outage_key"], "")
                self.assertEqual(st["alert_exhausted_key"], "scan_guard:outage:10")
                self.assertIsNone(st["pending_alert"])
        finally:
            wh.close()

    def test_transitions_outage_to_recovery_and_mismatch_replace_stale_alerts(self) -> None:
        # 1. Outage (HTTP 500) -> Recovery (HTTP 500) -> Restart + Retry (HTTP 204):
        #    NEVER sends stale outage alert after recovery; protection state & Jellyfin restore proceed immediately!
        wh = _WebhookServer([500, 500, 204])
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data_d, media_d, state_file = self._init_dirs(root)
                jf = _JfTriggers()

                rt = _make_runtime(
                    root=root,
                    data_d=data_d,
                    media_d=media_d,
                    state_file=state_file,
                    webhook_url=wh.url,
                    stable_cycles=1,
                    pause_jf=True,
                )
                rt.jellyfin = jf  # type: ignore[assignment]
                rt.run_cycle(force_all=True, now_epoch=100.0)

                saved = root / "canary.orig"
                (media_d / ".mount_ok").rename(saved)
                s_out = rt.run_cycle(force_all=True, now_epoch=110.0)
                self.assertEqual(s_out["scan_guard"]["status"], STATUS_OUTAGE)
                self.assertEqual(jf.triggers, [])
                self.assertEqual(rt._scan_guard_state["pending_alert"]["event_type"], "storage_outage")

                # Recover BEFORE outage retry becomes due -> stale outage replaced by storage_recovered.
                saved.rename(media_d / ".mount_ok")
                s_rec = rt.run_cycle(force_all=True, now_epoch=120.0)
                self.assertEqual(s_rec["scan_guard"]["status"], STATUS_HEALTHY)
                self.assertFalse(s_rec["scan_guard"]["blocked"])
                self.assertEqual(jf.triggers, jf.orig)
                self.assertEqual(wh.titles(), [
                    "Speicherausfall — Scan-Schutz aktiv",
                    "Speicher wiederhergestellt — Scan-Schutz aufgehoben",
                ])
                # Recovery webhook returned HTTP 500 -> stays pending across restart!
                self.assertEqual(rt._scan_guard_state["pending_alert"]["event_type"], "storage_recovered")

                rt2 = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url, stable_cycles=1)
                rt2.run_cycle(force_all=True, now_epoch=190.0)
                self.assertEqual(wh.count(), 3)
                self.assertEqual(wh.titles()[-1], "Speicher wiederhergestellt — Scan-Schutz aufgehoben")
                self.assertIsNone(rt2._scan_guard_state["pending_alert"])
                self.assertIn("scan_guard:recovered:110", rt2._scan_guard_state["sent_alert_keys"])

                # No duplicate recovery send on next steady-state cycle or restart
                rt3 = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url, stable_cycles=1)
                rt3.run_cycle(force_all=True, now_epoch=260.0)
                self.assertEqual(wh.count(), 3)

                # 2. Unsent outage -> identity mismatch supersedes stale outage; confirming hash clears stale mismatch.
                guard = StorageGuard(data_dir=str(data_d), media_dir=str(media_d), require_separate_device=False)
                st = default_scan_guard_state()
                evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=2, apply_actions=True, now=10.0)
                (media_d / ".mount_ok").rename(saved)
                evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=2, apply_actions=True, now=20.0)
                record_scan_guard_alert_result(state=st, dedup_key="scan_guard:outage:20", delivered=False)
                self.assertEqual(st["pending_alert"]["event_type"], "storage_outage")

                (media_d / ".mount_ok").write_text("fallback-v2\n", encoding="utf-8")
                r_mm = evaluate_scan_guard(guard=guard, state=st, required_stable_cycles=2, apply_actions=True, now=30.0)
                self.assertEqual(r_mm["status"], STATUS_MANUAL_CONFIRM)
                self.assertEqual(r_mm["cards"][0][1]["event_type"], "storage_identity_mismatch")
                self.assertEqual(st["pending_alert"]["event_type"], "storage_identity_mismatch")

                # Stale ack for superseded outage key must NOT clear mismatch pending_alert!
                record_scan_guard_alert_result(state=st, dedup_key="scan_guard:outage:20", delivered=True)
                self.assertEqual(st["pending_alert"]["event_type"], "storage_identity_mismatch")
                self.assertEqual(st["alerted_outage_key"], "")

                # Operator confirming hash transitions to stabilizing and clears stale mismatch prompt.
                r_conf = evaluate_scan_guard(
                    guard=guard,
                    state=st,
                    required_stable_cycles=2,
                    confirm_identity_hash=r_mm["pending_identity_confirm_hash"],
                    apply_actions=True,
                    now=40.0,
                )
                self.assertEqual(r_conf["status"], STATUS_STABILIZING)
                self.assertIsNone(st["pending_alert"])
                (media_d / ".mount_ok").unlink()
                saved.rename(media_d / ".mount_ok")
        finally:
            wh.close()

    def test_backward_compat_corrupt_state_at_least_once_disabled_and_dry_run(self) -> None:
        # Backward compatibility & strict bounding for old/corrupt states
        old_state = {"status": STATUS_OUTAGE, "alerted_outage_key": "scan_guard:outage:99", "outage_since": 99.0}
        norm_old = _normalize_state(old_state, 3)
        self.assertEqual(norm_old["alerted_outage_key"], "scan_guard:outage:99")
        self.assertIsNone(norm_old["pending_alert"])
        self.assertEqual(norm_old["sent_alert_keys"], [])

        corrupt = {
            "status": "unknown_garbage",
            "alerted_outage_key": 123,
            "pending_alert": {"key": "k", "event_type": "storage_outage", "card": {}, "attempts": True, "next_retry_at": float("nan")},
            "sent_alert_keys": [f"k{i}" for i in range(40)],
        }
        norm_corrupt = _normalize_state(corrupt, 2)
        self.assertEqual(norm_corrupt["status"], STATUS_OUTAGE)
        self.assertEqual(norm_corrupt["alerted_outage_key"], "")
        self.assertEqual(norm_corrupt["pending_alert"]["attempts"], 0)
        self.assertEqual(norm_corrupt["pending_alert"]["next_retry_at"], 0.0)
        self.assertEqual(len(norm_corrupt["sent_alert_keys"]), MAX_SENT_ALERT_KEYS)

        wh = _WebhookServer([204, 204])
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data_d, media_d, state_file = self._init_dirs(root)

                # Simulate crash after HTTP 204 succeeded and BEFORE post-send state write (at-least-once boundary):
                rt = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url)
                rt.run_cycle(force_all=True, now_epoch=100.0)
                (media_d / ".mount_ok").unlink()
                orig_save = rt._save_state
                pre_send_snapshot: dict[str, bytes] = {}

                def _capture_pre_send_save(*, force: bool = False) -> bool:
                    ok = orig_save(force=force)
                    if "bytes" not in pre_send_snapshot and state_file.exists():
                        data_now = json.loads(state_file.read_text(encoding="utf-8"))
                        if data_now.get("scan_guard", {}).get("pending_alert"):
                            pre_send_snapshot["bytes"] = state_file.read_bytes()
                    return ok

                rt._save_state = _capture_pre_send_save  # type: ignore[method-assign]
                rt.run_cycle(force_all=True, now_epoch=170.0)
                self.assertEqual(wh.count(), 1)
                self.assertIn("bytes", pre_send_snapshot)
                # Restore the pre-send 0600 snapshot to simulate SIGKILL after HTTP 204 and before post-send write.
                state_file.write_bytes(pre_send_snapshot["bytes"])

                # Restart loads pre-send state -> honestly retries once after backoff (at-least-once), then stops.
                rt2 = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=state_file, webhook_url=wh.url)
                rt2.run_cycle(force_all=True, now_epoch=170.0 + ALERT_RETRY_BASE_SEC + 10.0)
                self.assertEqual(wh.count(), 2)
                rt2.run_cycle(force_all=True, now_epoch=170.0 + 300.0)
                self.assertEqual(wh.count(), 2)

                # Disabled alerts and dry-run make zero HTTP calls and leave zero pending alerts / dry-run files.
                disabled_st = root / "disabled.json"
                rt_dis = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=disabled_st, webhook_url=wh.url, alerts_enabled=False)
                rt_dis.run_cycle(force_all=True, now_epoch=500.0)
                self.assertEqual(wh.count(), 2)
                self.assertIsNone(rt_dis._scan_guard_state["pending_alert"])

                dry_st = root / "dry.json"
                rt_dry = _make_runtime(root=root, data_d=data_d, media_d=media_d, state_file=dry_st, webhook_url=wh.url, apply_mode=False)
                rt_dry.run_cycle(force_all=True, now_epoch=600.0)
                self.assertEqual(wh.count(), 2)
                self.assertFalse(dry_st.exists())
        finally:
            wh.close()


if __name__ == "__main__":
    unittest.main()
