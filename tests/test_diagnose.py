"""三类状态识别器（diagnose）的规则单元测试，含抖动宽限语义。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from powerfleet.diagnose import (
    CONFIRMED_OFF, CONFIRMED_ON, DISCONNECTED, FORCE_OFF, PROC_EXITED_POWER_ON,
    REPORT_LAG, WAIT_OS_RECEIPT, classify_off_gate, classify_on_gate,
    classify_preflight,
)
from powerfleet.model import get_profile


def view(os_events=None, reports=None, polls=None) -> dict:
    return {
        "os_events": os_events or [],
        "bmc_reports": reports or [],
        "poll_results": {i + 1: p for i, p in enumerate(polls or [])},
    }


PROC_EXITED = {"kind": "PROC_EXITED", "t": 4.0}


class TestOffGateScriptedCases(unittest.TestCase):
    def test_case1_process_exited_but_still_on_in_window(self):
        v = view(os_events=[dict(PROC_EXITED)],
                 polls=[{"pid": 1, "ok": True, "t": 5.6, "state": "on",
                         "observed_at": 5.6}])
        d = classify_off_gate(6.0, get_profile("slow-bmc"), v, shutdown_t=0.5)
        self.assertEqual(d.label, PROC_EXITED_POWER_ON)
        self.assertEqual(d.action, "wait")

    def test_case2_stuck_beyond_deadline_orders_force_off(self):
        v = view(os_events=[{"kind": "PROC_EXITED", "t": 6.0}],
                 polls=[{"pid": 1, "ok": True, "t": 19.5, "state": "on",
                         "observed_at": 19.5}])
        d = classify_off_gate(20.0, get_profile("legacy"), v, shutdown_t=2.0)
        self.assertEqual(d.label, "STUCK_POWER_ON")
        self.assertEqual(d.action, FORCE_OFF)

    def test_case3a_report_lag_channel_reachable(self):
        v = view(reports=[{"seq": 1, "state": "on", "t_state": 0.2,
                           "t_recv": 4.6, "lag": 4.4}])
        d = classify_off_gate(5.0, get_profile("standard"), v, shutdown_t=0.0)
        self.assertEqual(d.label, REPORT_LAG)
        self.assertTrue(d.lag)
        self.assertEqual(d.action, "wait")

    def test_case3b_lagged_off_report_reconciles(self):
        v = view(os_events=[{"kind": "PROC_EXITED", "t": 2.0}],
                 reports=[{"seq": 1, "state": "off", "t_state": 3.0,
                            "t_recv": 9.0, "lag": 6.0}])
        d = classify_off_gate(9.2, get_profile("standard"), v, shutdown_t=0.0)
        self.assertEqual(d.label, CONFIRMED_OFF)
        self.assertEqual(d.action, "proceed")
        self.assertTrue(d.lag, "滞后 6s 的 Off 报告应带 lag 标记但放行")

    def test_fresh_off_poll_confirms_without_report(self):
        v = view(os_events=[{"kind": "PROC_EXITED", "t": 2.0}],
                 polls=[{"pid": 1, "ok": True, "t": 8.0, "state": "off",
                         "observed_at": 7.9}])
        d = classify_off_gate(8.5, get_profile("standard"), v)
        self.assertEqual(d.label, CONFIRMED_OFF)
        self.assertTrue(d.lag, "仅有轮询 Off、异步报告未到时应标记报告在途")


class TestDisconnectVsLag(unittest.TestCase):
    def _two_timeouts(self, oldest_t=3.0, newest_t=6.2):
        return view(polls=[
            {"pid": 1, "ok": False, "t": oldest_t, "error": "timeout"},
            {"pid": 2, "ok": False, "t": newest_t, "error": "timeout"},
        ])

    def test_no_grace_two_timeouts_is_disconnected(self):
        v = self._two_timeouts()
        d = classify_preflight(7.0, get_profile("standard"), v,
                               disconnect_grace_s=0.0)
        self.assertEqual(d.label, DISCONNECTED)
        self.assertEqual(d.action, "block")

    def test_within_grace_is_treated_as_lag_not_disconnect(self):
        # now=7，最旧失败 3.0 + 超时 3 → 估计中断约 7s < 12s 宽限
        v = self._two_timeouts()
        d = classify_preflight(7.0, get_profile("standard"), v,
                               disconnect_grace_s=12.0)
        self.assertEqual(d.label, REPORT_LAG)
        self.assertEqual(d.action, "wait")
        self.assertTrue(d.lag)

    def test_beyond_grace_is_disconnected_candidate(self):
        # now=20，最旧失败 6.0 + 3 → 年龄估计 17s > 12s
        v = view(polls=[
            {"pid": 1, "ok": False, "t": 6.0, "error": "timeout"},
            {"pid": 2, "ok": False, "t": 9.0, "error": "timeout"},
            {"pid": 3, "ok": False, "t": 12.0, "error": "timeout"},
        ])
        d = classify_off_gate(20.0, get_profile("standard"), v,
                              disconnect_grace_s=12.0)
        self.assertEqual(d.label, DISCONNECTED)
        self.assertEqual(d.action, "block")

    def test_successful_latest_poll_resets_failure_streak(self):
        # 三次失败后一个新鲜成功 Off → 直接确认断电，不再判断线
        v = view(polls=[
            {"pid": 1, "ok": False, "t": 10.0, "error": "timeout"},
            {"pid": 2, "ok": False, "t": 13.0, "error": "timeout"},
            {"pid": 3, "ok": False, "t": 16.0, "error": "timeout"},
            {"pid": 4, "ok": True, "t": 19.0, "state": "off",
             "observed_at": 18.9},
        ])
        d = classify_off_gate(19.5, get_profile("standard"), v,
                              disconnect_grace_s=12.0)
        self.assertEqual(d.label, CONFIRMED_OFF)

    def test_command_rejected_is_hard_down_even_without_poll_streak(self):
        v = view(polls=[{"pid": 1, "ok": True, "t": 2.0, "state": "on",
                         "observed_at": 2.0}])
        d = classify_preflight(5.0, get_profile("standard"), v,
                               command_rejected_unreachable=True,
                               disconnect_grace_s=12.0)
        self.assertEqual(d.label, DISCONNECTED)


class TestWaitLabels(unittest.TestCase):
    def test_no_os_ack_yet_is_wait_os_receipt(self):
        v = view(polls=[{"pid": 1, "ok": True, "t": 1.2, "state": "on",
                         "observed_at": 1.2}])
        d = classify_off_gate(1.5, get_profile("standard"), v, shutdown_t=0.0)
        self.assertEqual(d.label, WAIT_OS_RECEIPT)

    def test_preflight_success_is_confirmed_on(self):
        v = view(polls=[{"pid": 1, "ok": True, "t": 2.0, "state": "on",
                         "observed_at": 2.0}])
        d = classify_preflight(2.5, get_profile("standard"), v)
        self.assertEqual(d.label, CONFIRMED_ON)

    def test_on_gate_confirms_on(self):
        v = view(polls=[{"pid": 1, "ok": True, "t": 5.0, "state": "on",
                         "observed_at": 5.0}])
        d = classify_on_gate(5.5, get_profile("standard"), v, power_on_t=1.0)
        self.assertEqual(d.label, CONFIRMED_ON)

    def test_on_gate_two_failures_is_disconnected(self):
        v = view(polls=[
            {"pid": 1, "ok": False, "t": 4.0, "error": "timeout"},
            {"pid": 2, "ok": False, "t": 7.0, "error": "timeout"},
        ])
        d = classify_on_gate(8.0, get_profile("standard"), v, power_on_t=0.0)
        self.assertEqual(d.label, DISCONNECTED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
