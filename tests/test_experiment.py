"""实验矩阵、聚合、产物落盘与 CLI 端到端测试。"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from powerfleet.cli import main as cli_main
from powerfleet.experiment import aggregate_rows, paired_deltas, run_matrix
from powerfleet.report import audit_checks, write_outputs


class TestMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.matrix = run_matrix(seeds=(1,))

    def test_matrix_shape(self):
        # 7 个场景组 × 1 种子 × 2 策略 = 14 次运行
        self.assertEqual(len(self.matrix.results), 14)
        self.assertEqual(len(self.matrix.rows), 14)
        self.assertEqual(len(self.matrix.scenario_names), 7)
        self.assertEqual(len(self.matrix.agg), 14)   # 7 组 × 2 策略
        self.assertEqual(len(paired_deltas(self.matrix.rows)), 7)

    def test_aggregation_fields(self):
        agg = {(a["group"], a["policy"]): a for a in self.matrix.agg}
        d = agg[("bmc-disconnect", "domain_reconcile")]
        self.assertEqual(d["n"], 1)
        self.assertEqual(d["n_blocked"], 1)
        self.assertEqual(d["n_completed"], 0)
        self.assertEqual(d["exposure_mean"], 0.0)
        h = agg[("bmc-disconnect", "host_receipt")]
        self.assertEqual(h["n_completed"], 1)
        self.assertGreater(h["exposure_mean"], 0.0)

    def test_domain_policy_zero_exposure_in_matrix(self):
        for r in self.matrix.rows:
            if r["policy"] == "domain_reconcile":
                self.assertEqual(r["exposure_s"], 0.0,
                                 f"{r['scenario']} 域核对不应有暴露")
                self.assertEqual(r["unsafe_starts"], 0)

    def test_audit_checks_strict_labels_all_correct(self):
        audits = audit_checks(self.matrix)
        for label, c in audits["checks"].items():
            if c["total"]:
                self.assertEqual(c["correct"], c["total"],
                                 f"{label} 真值核对存在错判: {c}")
        sf = audits["safety"]
        self.assertEqual(sf["domain_runs_total"], 7)
        self.assertEqual(sf["domain_runs_zero_exposure"], 7)
        self.assertEqual(sf["domain_unsafe_starts_total"], 0)
        self.assertEqual(sf["disconnect_group_blocked"], 1)
        self.assertEqual(sf["flaky_group_completed"], 1)

    def test_write_outputs_produces_report_data_and_svgs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            paths = write_outputs(self.matrix, tmp)
            self.assertTrue((tmp / "REPORT.md").exists())
            self.assertTrue((tmp / "comparison.json").exists())
            self.assertTrue((tmp / "comparison.csv").exists())
            for name in ("duration.svg", "exposure.svg", "tradeoff.svg"):
                p = tmp / "charts" / name
                self.assertTrue(p.exists(), name)
                root = ET.parse(p).getroot()  # 良构 XML
                self.assertIn("svg", root.tag)
                text = p.read_text(encoding="utf-8")
                self.assertIn("#2a78d6", text.lower().replace(" ", ""))
                self.assertIn("#eb6834", text.lower().replace(" ", ""))
                self.assertIn("<title>", text)  # 悬停提示层

            payload = json.loads((tmp / "comparison.json").read_text(encoding="utf-8"))
            self.assertEqual(len(payload["rows"]), 14)
            self.assertIn("audit_checks", payload)
            self.assertEqual(len(payload["runs"]), 14)  # 完整 trace 落盘

            csv_text = (tmp / "comparison.csv").read_text(encoding="utf-8-sig")
            header = csv_text.splitlines()[0]
            for col in ("scenario", "group", "policy", "exposure_s",
                        "unsafe_starts", "diag_CONFIRMED_OFF"):
                self.assertIn(col, header)
            self.assertEqual(len(csv_text.splitlines()), 15)  # 表头 + 14 行

            report = (tmp / "REPORT.md").read_text(encoding="utf-8")
            for needle in ("结论摘要", "聚合结果", "配对明细", "分类识别",
                           "误操作窗口", "host_receipt", "domain_reconcile"):
                self.assertIn(needle, report)
            self.assertIn("charts/duration.svg", report)
            self.assertTrue(paths["report"] == tmp / "REPORT.md")


class TestCli(unittest.TestCase):
    def test_diagnose_command_returns_zero(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["diagnose"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("PROC_EXITED_POWER_ON", out)
        self.assertIn("DISCONNECTED", out)
        self.assertIn("REPORT_LAG", out)

    def test_scenarios_command_returns_zero(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["scenarios"])
        self.assertEqual(rc, 0)
        self.assertIn("bmc-flaky", buf.getvalue())

    def test_compare_cli_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["compare", "--seeds", "1", "--out", tmp,
                               "--quiet"])
            self.assertEqual(rc, 0)
            self.assertTrue((Path(tmp) / "REPORT.md").exists())
            self.assertTrue((Path(tmp) / "comparison.json").exists())
            self.assertIn("report", buf.getvalue().lower())

    def test_run_command_json(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["run", "--scenario", "demo",
                           "--policy", "domain_reconcile", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["policy"], "domain_reconcile")
        self.assertEqual(payload["exposure_s"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
