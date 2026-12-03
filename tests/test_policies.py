"""策略层测试：波次容量、两策略端到端安全差异、断线/抖动行为、确认探针状态机。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from powerfleet.engine import run_simulation
from powerfleet.model import DomainSpec, HostSpec, Scenario
from powerfleet.policies import (
    POLL_INTERVAL_S, DomainReconcilePolicy, HostReceiptPolicy, build_waves,
)
from powerfleet.scenarios import demo_scenario, matrix_scenarios


def _group_scenario(group: str, seed: int = 1) -> Scenario:
    return next(s for s in matrix_scenarios((seed,)) if s.group == group)


class TestWavePlan(unittest.TestCase):
    def test_batch_wave_size_respects_redundancy_cap(self):
        dom = DomainSpec(id="b", mode="batch", min_online=5,
                         hosts=[HostSpec(f"h{i}") for i in range(8)])
        sc = Scenario(name="cap", domains=[dom])
        waves = build_waves(sc)
        sizes = [len(w.hosts) for w in waves]
        self.assertEqual(max(sizes), 8 - 5)       # 每波至多 n-K=3
        self.assertTrue(all(s <= 3 for s in sizes))
        covered = [h for w in waves for h in w.hosts]
        self.assertEqual(sorted(covered), [f"h{i}" for i in range(8)])
        self.assertEqual(len(waves), 3)           # 3 + 3 + 2

    def test_batch_k3_n6_waves(self):
        dom = DomainSpec(id="b", mode="batch", min_online=3,
                         hosts=[HostSpec(f"h{i}") for i in range(6)])
        waves = build_waves(Scenario(name="c", domains=[dom]))
        self.assertEqual([len(w.hosts) for w in waves], [3, 3])

    def test_shared_domain_is_one_full_domain_wave(self):
        dom = DomainSpec(id="s", mode="shared", shared_device="SD-x",
                         hosts=[HostSpec(f"h{i}", model=m)
                                for i, m in enumerate(("fast", "slow-bmc", "legacy"))])
        waves = build_waves(Scenario(name="s", domains=[dom]))
        self.assertEqual(len(waves), 1)
        self.assertEqual(waves[0].hosts, ("h0", "h1", "h2"))
        self.assertEqual(waves[0].shared_target, "shared:s")


class TestHostReceiptBaseline(unittest.TestCase):
    def test_demo_host_policy_has_exposure_and_unsafe_starts(self):
        res = run_simulation(demo_scenario(seed=7), "host_receipt")
        self.assertEqual(res.status, "completed")
        self.assertGreater(res.exposure_s, 0.0)
        self.assertGreaterEqual(res.unsafe_starts, 1)
        # 基线从不强制断电、也不记录任何 BMC Off 确认
        self.assertEqual(res.force_off_count, 0)
        self.assertGreater(res.unverified_starts, 0)
        # 离线 c3 的上电命令被拒且无重试 → 结束时仍断电
        self.assertIn("c3", res.final_unpowered)

    def test_offline_group_host_policy_runs_through_unverified(self):
        sc = _group_scenario("bmc-disconnect", 1)
        res = run_simulation(sc, "host_receipt")
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.services_started, res.services_expected)
        self.assertEqual(res.unverified_starts, res.services_expected,
                         "主机回执策略对所有作业都没有 BMC Off 确认")
        self.assertGreater(res.exposure_s, 0.0)
        self.assertIn("sc4", res.final_unpowered)
        self.assertIn("sc5", res.final_unpowered)


class TestDomainReconcileSafety(unittest.TestCase):
    def test_demo_domain_policy_zero_exposure_force_and_blocks_rack_c(self):
        res = run_simulation(demo_scenario(seed=7), "domain_reconcile")
        self.assertEqual(res.status, "blocked")
        self.assertEqual(res.waves_blocked, 1)
        self.assertEqual(res.exposure_s, 0.0)
        self.assertEqual(res.unsafe_starts, 0)
        self.assertEqual(res.unverified_starts, 0)
        self.assertEqual(res.final_unpowered, [])
        # a4 是脚本化卡死 legacy → 恰好 1 次强制断电并核对成功
        self.assertGreaterEqual(res.force_off_count, 1)
        # 阻断的是 rack-c 预检波次；该域没有任何作业区间
        self.assertTrue(any(b["wave"] == "rack-c#w0" for b in res.blocked_waves))
        self.assertTrue(all(w["target"] != "rack-c" or w["target_type"] != "domain"
                            for w in res.service_windows))
        blocked = next(b for b in res.blocked_waves if b["wave"] == "rack-c#w0")
        self.assertEqual(blocked["phase"], "preflight")

    def test_offline_group_blocks_before_any_service(self):
        for seed in (1, 2, 3, 4, 5):
            res = run_simulation(_group_scenario("bmc-disconnect", seed),
                                 "domain_reconcile")
            self.assertEqual(res.status, "blocked", f"seed={seed}")
            self.assertEqual(res.waves_blocked, 1, f"seed={seed}")
            self.assertEqual(res.services_started, 0,
                             f"seed={seed}：预检阻断前不得下发任何作业")
            self.assertEqual(res.exposure_s, 0.0, f"seed={seed}")
            self.assertEqual(res.unsafe_starts, 0, f"seed={seed}")
            self.assertEqual(res.blocked_waves[0]["phase"], "preflight")
            texts = " ".join(t["text"] for t in res.trace)
            self.assertIn("即时确认探针", texts)
            self.assertIn("持续不可达", texts)

    def test_flaky_group_completes_with_zero_exposure(self):
        # 回归：节拍轮询 + 宽限/探针不得把 3–9s 瞬断误判为持续断线
        for seed in (1, 2, 3, 4, 5):
            res = run_simulation(_group_scenario("bmc-flaky", seed),
                                 "domain_reconcile")
            self.assertEqual(res.status, "completed",
                             f"flaky seed={seed} 应穿透瞬断完成，实际 {res.status}")
            self.assertEqual(res.exposure_s, 0.0, f"seed={seed}")
            self.assertEqual(res.unsafe_starts, 0, f"seed={seed}")
            self.assertEqual(res.waves_blocked, 0, f"seed={seed}")

    def test_all_matrix_domain_runs_zero_exposure(self):
        for group in ("shared-fast", "shared-slow", "batch-normal", "batch-slow",
                      "bmc-flaky", "mixed-fleet"):
            for seed in (1, 2):
                res = run_simulation(_group_scenario(group, seed),
                                     "domain_reconcile")
                self.assertEqual(res.exposure_s, 0.0, f"{group} s{seed}")
                self.assertEqual(res.unsafe_starts, 0, f"{group} s{seed}")


class TestPollCadenceAndConfirmProbe(unittest.TestCase):
    def _policy(self):
        sc = Scenario(name="unit",
                      domains=[DomainSpec(id="d", hosts=[HostSpec("h1")],
                                          mode="shared")])
        return DomainReconcilePolicy(sc)

    def test_cadence_issues_poll_every_interval_without_waiting(self):
        p = self._policy()
        rt = p.rt["h1"]
        views = {"h1": {"poll_results": {}}}
        actions = []
        p._poll_if_needed(actions, rt, views, 0.0)
        self.assertEqual(len(actions), 1)
        pid1 = rt.poll_pid
        # 第一个轮询仍在途（结果未回），2s 节拍到点仍应再发一发
        p._poll_if_needed(actions, rt, views, POLL_INTERVAL_S)
        self.assertEqual(len(actions), 2)
        self.assertNotEqual(rt.poll_pid, pid1)
        # 未到节拍不发
        p._poll_if_needed(actions, rt, views, POLL_INTERVAL_S + 0.5)
        self.assertEqual(len(actions), 2)
        # 结果回来后标记回收，下一节拍继续
        views["h1"]["poll_results"][rt.poll_pid] = {
            "pid": rt.poll_pid, "ok": True, "t": 4.0, "state": "on"}
        p._poll_if_needed(actions, rt, views, 4.0)
        self.assertEqual(len(actions), 3)

    def test_confirm_probe_success_cancels_block(self):
        p = self._policy()
        rt = p.rt["h1"]
        views = {"h1": {"poll_results": {}}}
        actions = []
        # 第一次 DISCONNECTED 候选：武装并发出探针，不阻断
        self.assertFalse(p._disconnect_confirm(12.5, rt, views, actions, "h1"))
        self.assertTrue(rt.block_armed)
        self.assertEqual(len(actions), 1)
        probe_pid = rt.block_probe_pid
        # 探针在途
        self.assertFalse(p._disconnect_confirm(13.0, rt, views, [], "h1"))
        # 探针成功 → 撤销武装
        views["h1"]["poll_results"][probe_pid] = {
            "pid": probe_pid, "ok": True, "t": 13.8, "state": "off"}
        self.assertFalse(p._disconnect_confirm(14.0, rt, views, [], "h1"))
        self.assertFalse(rt.block_armed)
        self.assertIsNone(rt.block_probe_pid)

    def test_confirm_probe_failure_confirms_disconnect(self):
        p = self._policy()
        rt = p.rt["h1"]
        views = {"h1": {"poll_results": {}}}
        actions = []
        p._disconnect_confirm(12.5, rt, views, actions, "h1")
        probe_pid = rt.block_probe_pid
        views["h1"]["poll_results"][probe_pid] = {
            "pid": probe_pid, "ok": False, "t": 15.5, "error": "timeout"}
        self.assertTrue(p._disconnect_confirm(15.5, rt, views, [], "h1"))


class TestPolicyComparisonOnSameWorldScript(unittest.TestCase):
    def test_both_policies_share_pre_sampled_script(self):
        from powerfleet.simulator import World
        sc = _group_scenario("mixed-fleet", 3)
        w_h = World(sc, "host_receipt")
        w_d = World(sc, "domain_reconcile")
        for hid in sc.host_ids():
            th = w_h.timings[hid]
            td = w_d.timings[hid]
            self.assertEqual((th.drain, th.tail, th.stuck,
                              th.bmc_state_delay, th.report_delay,
                              th.link_events),
                             (td.drain, td.tail, td.stuck,
                              td.bmc_state_delay, td.report_delay,
                              td.link_events))

    def test_policy_factory(self):
        sc = demo_scenario(seed=1)
        self.assertIsInstance(HostReceiptPolicy(sc), HostReceiptPolicy)
        self.assertIsInstance(DomainReconcilePolicy(sc), DomainReconcilePolicy)
        from powerfleet.policies import make_policy
        self.assertIsInstance(make_policy("host_receipt", sc), HostReceiptPolicy)
        self.assertIsInstance(make_policy("domain_reconcile", sc),
                              DomainReconcilePolicy)
        with self.assertRaises(KeyError):
            make_policy("nope", sc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
