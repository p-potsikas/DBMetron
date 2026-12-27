"""Runs with the same conditions form one group with a mean and a 95% interval."""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from dbmetron import api, research


def run(i, ops=100, **test):
    return dict(
        id=f"r{i}",
        engine="cassandra",
        connection_mode="ip",
        dbmetron_version="0.21.0",
        complete=True,
        status="done",
        elapsed_s=60,
        cluster={},
        measurement=dict(host_monitoring=True),
        nodes=[dict(name="n", ip="192.0.2.1", version="5.0.2")],
        test=dict(
            dict(
                workload="A",
                mix=dict(read=50, update=50, insert=0, scan=0, readmodifywrite=0),
                distribution="zipfian",
                gb=10,
                threads=64,
                load_threads=128,
                target=0,
                warmup=60,
                before=300,
                after=600,
                action="none",
                note="",
            ),
            **test,
        ),
        result=dict(
            phases=dict(
                load=dict(ops_mean=ops * 2),
                before=dict(ops_mean=ops, read_p99_median_ms=2),
            ),
            resources=dict(before=dict(n=dict(cpu_pct_mean=50))),
        ),
    )


class Repetitions(unittest.TestCase):
    def groups(self, *items):
        return [sorted(g["ids"]) for g in research.repetitions(items)]

    def test_mean_and_interval(self):
        (group,) = research.repetitions([run(1, 90), run(2, 100), run(3, 110)])
        s = group["phases"]["before"][""]["ops_mean"]
        self.assertEqual((s["n"], s["mean"], s["sd"]), (3, 100, 10))
        self.assertAlmostEqual(s["high"] - s["mean"], 24.8414, places=3)
        self.assertEqual(group["phases"]["load"][""]["ops_mean"]["mean"], 200)
        self.assertIn("192.0.2.1", group["phases"]["before"])

    def test_launch_options_do_not_split_a_group(self):
        series = run(
            2,
            execution_mode="sweep",
            sweep_rates=[0, 10],
            repetitions=3,
            thread_mode="shared",
            keyspace="dbmetron_x",
            reset=dict(nodes=[]),
            cold_start=False,
            load_retries=10,
        )
        series["batch"] = dict(id="s", total=6)
        self.assertEqual(self.groups(run(1), series), [["r1", "r2"]])

    def test_different_conditions_stay_apart(self):
        for change in (
            dict(gb=20),
            dict(threads=32),
            dict(target=5000),
            dict(before=60),
            dict(note="LCS"),
            dict(cold_start=True),
            dict(cl="QUORUM"),
            dict(future_option=1),
            dict(execution_mode="operations", operation_count=1000),
        ):
            with self.subTest(change):
                self.assertEqual(self.groups(run(1), run(2, **change)), [])
        for key, value in (
            ("nodes", [dict(name="n", ip="192.0.2.2", version="5.0.2")]),
            ("nodes", [dict(name="n", ip="192.0.2.1", version="5.0.3")]),
            ("measurement", dict(host_monitoring=False)),
        ):
            self.assertEqual(self.groups(run(1), dict(run(2), **{key: value})), [])

    def test_only_completed_experiments_count(self):
        unfinished = dict(run(2), complete=False)
        recording = dict(run(3), kind="recording")
        self.assertEqual(self.groups(run(1), unfinished, recording), [])

    def test_older_zipfian_runs_with_inserts_stay_apart(self):
        mix = dict(read=0, update=0, insert=5, scan=95, readmodifywrite=0)
        old, new, newer = (run(i, workload="E", mix=mix) for i in range(3))
        old["dbmetron_version"] = "0.19.0"
        new["dbmetron_version"] = "0.20.0"
        self.assertEqual(self.groups(old, new, newer), [["r1", "r2"]])
        # Without inserts the measurement did not change.
        plain = dict(run(4), dbmetron_version="0.19.0")
        self.assertEqual(self.groups(plain, run(5)), [["r4", "r5"]])

    def test_retried_load_counts_only_for_the_run(self):
        retried = run(2, load_threads=64, planned_load_threads=128)
        (group,) = research.repetitions([run(1), retried])
        self.assertEqual(group["phases"]["before"][""]["ops_mean"]["n"], 2)
        self.assertEqual(group["phases"]["load"][""]["ops_mean"]["n"], 1)

    def test_intervals_beyond_the_table(self):
        self.assertAlmostEqual(research.t95(30), 2.0422725, places=5)
        self.assertAlmostEqual(research.t95(100), 1.9839715, places=6)

    def test_deleting_a_run_updates_the_group(self):
        with tempfile.TemporaryDirectory() as work:
            client = api.create_app(Path(work)).test_client()
            for i, ops in enumerate((90, 100, 140)):
                folder = Path(work) / "runs" / f"r{i}"
                folder.mkdir(parents=True)
                (folder / "run.json").write_text(json.dumps(deepcopy(run(i, ops))))

            def mean():
                (group,) = [
                    m["group"] for m in client.get("/api/runs").json if "group" in m
                ]
                return group["phases"]["before"][""]["ops_mean"]["mean"]

            self.assertEqual(mean(), 110)
            response = client.post(
                "/api/runs/delete", json=dict(ids=["r2"], confirm=["r2"])
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(mean(), 95)


if __name__ == "__main__":
    unittest.main()
