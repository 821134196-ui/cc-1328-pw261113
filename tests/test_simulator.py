"""模拟器 / 离散事件世界的测试：事件顺序、确定性、链路模型、真值区间。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from powerfleet.model import DomainSpec, HostSpec, Scenario
from powerfleet.scenarios import matrix_scenarios
from powerfleet.simulator import Action, World


def _drive(world: World, until: float, step: float = 0.5) -> None:
    t = 0.0
    while t < until - 1e-9:
        t = min(t + step, until)
        world.process_due(t)


def _one_host_scenario(bmc_mode: str = "connected", model: str = "fast",
                       stuck=None, seed: int = 1) -> Scenario:
    return Scenario(
        name=f"t-{bmc_mode}-{model}",
        domains=[DomainSpec(id="d1",
                            hosts=[HostSpec("h1", model=model, bmc_mode=bmc_mode,
                                            stuck=stuck)],
                            mode="shared")],
        seed=seed, horizon_s=300.0)


class TestEventOrdering(unittest.TestCase):
    def test_os_ack_precedes_or_accompanies_rail_off_and_bmc_report(self):
        sc = _one_host_scenario(model="standard", seed=3)
        w = World(sc)
        w.apply(Action(kind="os_shutdown", aid=1, host="h1"), now=0.0)
        _drive(w, 30.0)

        os_times = [e["t"] for e in w.os_events["h1"] if e["kind"] == "PROC_EXITED"]
        rail_off = [t for (t, h, s) in w.power_log if h == "h1" and s == "off"]
        self.assertTrue(os_times, "应收到 OS PROC_EXITED 回执")
        self.assertTrue(rail_off, "电源轨最终应变为 off")
        # OS 回执时刻 = 下发 + drain；真实断电在回执之后（ack + tail）
        self.assertLessEqual(os_times[0], rail_off[0] + 1e-9)
        # BMC 传感器状态与报告最终都到达 off（链路正常）
        bmc_off = [t for (t, h, s) in w.bmc_state_log if h == "h1" and s == "off"]
        reports = w.bmc_reports["h1"]
        self.assertTrue(bmc_off, "BMC 传感器状态应更新为 off")
        self.assertTrue(any(r["state"] == "off" for r in reports),
                        "应收到 BMC Off 报告")
        off_report = [r for r in reports if r["state"] == "off"][0]
        self.assertGreaterEqual(off_report["t_recv"], off_report["t_state"] - 1e-9)

    def test_stuck_host_never_powers_off_without_force(self):
        sc = _one_host_scenario(model="legacy", stuck=True, seed=1)
        w = World(sc)
        w.apply(Action(kind="os_shutdown", aid=1, host="h1"), now=0.0)
        _drive(w, 60.0)
        rail_states = [s for (_, h, s) in w.power_log if h == "h1"]
        self.assertNotIn("off", rail_states,
                         "脚本化卡死主机在 OS 关机后不应自行断电")
        # BMC 强制断电后才出现 rail off
        w.apply(Action(kind="bmc_power_off", aid=2, host="h1", force=True), now=60.0)
        _drive(w, 63.0)
        rail_states2 = [s for (_, h, s) in w.power_log if h == "h1"]
        self.assertIn("off", rail_states2)


class TestDeterminism(unittest.TestCase):
    def test_same_seed_builds_identical_timing_script(self):
        scs = matrix_scenarios((1, 2))
        sc = next(s for s in scs if s.group == "mixed-fleet" and s.seed == 1)

        def script(w: World):
            return {hid: (
                round(t.drain, 6), round(t.tail, 6), t.stuck,
                round(t.bmc_state_delay, 6), round(t.report_delay, 6),
                round(t.poll_rtt, 6), t.poll_timeout,
                [(round(tt, 6), st) for tt, st in t.link_events],
            ) for hid, t in w.timings.items()}

        w1 = World(sc, "host_receipt")
        w2 = World(sc, "domain_reconcile")
        self.assertEqual(script(w1), script(w2))

    def test_different_seeds_produce_different_scripts(self):
        scs = matrix_scenarios((1, 2))
        a = next(s for s in scs if s.group == "shared-slow" and s.seed == 1)
        b = next(s for s in scs if s.group == "shared-slow" and s.seed == 2)
        wa, wb = World(a), World(b)
        sig_a = [(h, round(t.drain, 4), t.stuck) for h, t in sorted(wa.timings.items())]
        sig_b = [(h, round(t.drain, 4), t.stuck) for h, t in sorted(wb.timings.items())]
        self.assertNotEqual(sig_a, sig_b)

    def test_rerun_simulation_is_deterministic(self):
        from powerfleet.engine import run_simulation
        from powerfleet.scenarios import demo_scenario
        sc = demo_scenario(seed=7)
        r1 = run_simulation(sc, "domain_reconcile")
        r2 = run_simulation(sc, "domain_reconcile")
        self.assertEqual(r1.to_dict(), r2.to_dict())
        h1 = run_simulation(sc, "host_receipt")
        h2 = run_simulation(sc, "host_receipt")
        self.assertEqual(h1.to_dict(), h2.to_dict())


class TestLinkModes(unittest.TestCase):
    def test_offline_poll_times_out_and_reports_dropped(self):
        sc = _one_host_scenario(bmc_mode="offline", model="standard", seed=1)
        w = World(sc)
        self.assertFalse(w.hosts["h1"].bmc_link)
        w.apply(Action(kind="bmc_poll", aid=1, host="h1", pid=1), now=0.5)
        _drive(w, 10.0)
        res = w.snapshot()["h1"]["poll_results"][1]
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "timeout")

        # 关机后的 Off 报告在链路断开期间被丢弃
        w.apply(Action(kind="os_shutdown", aid=2, host="h1"), now=10.0)
        _drive(w, 40.0)
        self.assertEqual(w.bmc_reports["h1"], [])
        self.assertTrue(any(n["kind"] == "report_dropped_link_down"
                            for n in w.world_notes))

    def test_flaky_link_has_down_and_recovery_events(self):
        sc = next(s for s in matrix_scenarios((1,))
                   if s.group == "bmc-flaky")
        w = World(sc)
        flaky_hosts = [h.id for d in sc.domains for h in d.hosts
                        if h.bmc_mode == "flaky"]
        self.assertTrue(flaky_hosts)
        _drive(w, sc.horizon_s, step=1.0)
        for h in flaky_hosts:
            downs = [t for (t, hh, up) in w.link_log if hh == h and up is False]
            ups = [t for (t, hh, up) in w.link_log if hh == h and up is True]
            self.assertTrue(downs, f"{h} 应有 LINK_DOWN")
            self.assertTrue(any(u > d for d in downs for u in ups),
                            f"{h} 抖动中断后应有恢复 LINK_UP")


class TestTruthIntervals(unittest.TestCase):
    def test_domain_on_intervals_is_union_of_members(self):
        sc = Scenario(
            name="union",
            domains=[DomainSpec(id="d", hosts=[
                HostSpec("h1", model="fast"),
                HostSpec("h2", model="standard"),
            ], mode="shared")],
            seed=5, horizon_s=200.0)
        w = World(sc)
        w.apply(Action(kind="os_shutdown", aid=1, host="h1"), now=0.0)
        w.apply(Action(kind="os_shutdown", aid=2, host="h2"), now=0.0)
        _drive(w, 40.0)

        i1 = w.power_intervals("h1")
        i2 = w.power_intervals("h2")
        off1 = [e for (s, e, st) in i1 if st == "off" and e == float("inf")]
        off2 = [e for (s, e, st) in i2 if st == "off" and e == float("inf")]
        # 两台都应已断电；各自 off 区间起点即断电时刻
        off_t1 = [t for (t, h, s) in w.power_log if h == "h1" and s == "off"][0]
        off_t2 = [t for (t, h, s) in w.power_log if h == "h2" and s == "off"][0]

        union = w.domain_on_intervals("d")
        self.assertTrue(union)
        start, end = union[0]
        self.assertAlmostEqual(start, 0.0, places=6)
        # 域并集 On 区间持续到最后一台主机断电
        self.assertAlmostEqual(end, max(off_t1, off_t2), places=6)
        self.assertEqual(len(off1), 1)
        self.assertEqual(len(off2), 1)

    def test_truth_at_reads_latest_state(self):
        sc = _one_host_scenario(seed=2)
        w = World(sc)
        w.apply(Action(kind="os_shutdown", aid=1, host="h1"), now=0.0)
        _drive(w, 20.0)
        truth = w.truth_at(20.0, "h1")
        self.assertEqual(truth["rail_power"], "off")
        self.assertEqual(w.final_power("h1"), "off")


if __name__ == "__main__":
    unittest.main(verbosity=2)
