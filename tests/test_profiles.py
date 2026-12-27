"""Saved settings and "Run again" restore an experiment without weakening its confirmations."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dbmetron import api, profiles
from dbmetron.job import Job
from dbmetron.settings import LabError, write_json

IP = "?engine=cassandra&mode=ip"


class Profiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.job = Job()
        patcher = patch.object(api, "JOB", self.job)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = api.create_app(self.root).test_client()
        self.path = next(self.root.rglob("ip")) / "profiles.json"

    def post(self, action, **data):
        return self.client.post(f"/api/profiles/{action}{IP}", json=data)

    def archive(self, rid="run1", **changes):
        test = dict(
            gb=5,
            workload="B",
            mix=dict(read=95, update=5, insert=0, scan=0, readmodifywrite=0),
            distribution="zipfian",
            threads=96,
            load_threads=48,
            load_retries=10,
            target=0,
            warmup=60,
            before=120,
            after=0,
            note="baseline",
            reload=True,
            rf=3,
            cl="QUORUM",
            compression=True,
            action="none",
            node=None,
            keyspace="dbmetron_0123456789abcdef",
            execution_mode="time",
            repetitions=1,
            strict_research=False,
            load_recovery=False,
            cold_start=False,
            thread_mode="manual",
            reset=dict(nodes=["192.0.2.1"], keyspaces=["old"]),
        )
        test.update(changes.pop("test", {}))
        meta = dict(
            engine="cassandra",
            connection_mode="ip",
            nodes=[dict(name="192.0.2.1", ip="192.0.2.1")],
            test=test,
        )
        meta.update(changes)
        folder = self.root / "runs" / rid
        folder.mkdir(parents=True)
        write_json(folder / "run.json", meta)
        return self.client.get(f"/api/runs/{rid}/settings{IP}")

    def test_save_replace_and_delete(self):
        self.assertEqual(self.client.get("/api/profiles" + IP).json, [])
        saved = self.post("save", name="  Δοκιμή   A ", settings=dict(gb=7)).json
        self.assertEqual(saved[0]["name"], "Δοκιμή A")
        self.assertEqual(saved[0]["settings"]["gb"], 7)
        again = dict(name="Δοκιμή A", settings=dict(gb=9))
        self.assertEqual(self.post("save", **again).status_code, 400)
        self.assertEqual(
            self.post("save", **again, replace=True).json[0]["settings"]["gb"], 9
        )
        self.assertEqual(
            self.client.get("/api/profiles?engine=cassandra&mode=managed").json, []
        )
        self.assertEqual(self.post("delete", name="Δοκιμή A").json, [])
        self.assertEqual(self.post("delete", name="Δοκιμή A").status_code, 400)

    def test_passwords_and_confirmations_are_not_stored(self):
        self.post(
            "save",
            name="cold",
            settings=dict(
                cold_start=True,
                warmup=300,
                sudo_passwords={"192.0.2.1": "hunter2"},
                password="hunter2",
                confirm_reset=dict(nodes=[], keyspaces=[]),
                profile="connection",
            ),
        )
        text = self.path.read_text()
        self.assertNotIn("hunter2", text)
        self.assertNotIn("confirm", text)
        settings = json.loads(text)[0]["settings"]
        self.assertNotIn("profile", settings)
        self.assertTrue(settings["cold_start"])
        self.assertEqual(settings["warmup"], 0)

    def test_invalid_input(self):
        for data in (
            dict(name="", settings={}),
            dict(name="x" * 81, settings={}),
            dict(name="a\u0000b", settings={}),
            dict(name="a", settings=[]),
            dict(name="a", settings=dict(gb=0)),
            dict(name="a", settings=dict(cold_start="yes")),
            dict(name="a", settings=dict(thread_mode="shared")),
            dict(name="a", settings=dict(workload="custom")),
        ):
            with self.subTest(data=data):
                self.assertEqual(self.post("save", **data).status_code, 400)
        self.assertFalse(self.path.exists())

    def test_every_execution_mode_is_stable_when_saved_again(self):
        store = api.IPStore(api.IP_ADAPTERS["cassandra"], self.root)
        cases = [
            dict(execution_mode="time", repetitions=5),
            dict(execution_mode="operations", operation_count=5000),
            dict(execution_mode="hybrid", operation_count=5000),
            dict(execution_mode="sweep", sweep_rates=[100, 200]),
            dict(execution_mode="coverage", workload="C", coverage_seed=7),
            dict(execution_mode="size_sweep", workload="C", dataset_sizes=[1, 2]),
            dict(
                execution_mode="size_sweep", size_protocol="time", dataset_sizes=[1, 2]
            ),
            dict(
                workload="custom",
                mix=dict(read=50, update=0, insert=0, scan=50, readmodifywrite=0),
                maxscanlength=20,
            ),
        ]
        for data in cases:
            with self.subTest(data=data):
                first = profiles.settings(store, data)
                self.assertEqual(profiles.settings(store, first), first)
                for key, value in data.items():
                    self.assertEqual(first[key], value)

    def test_manual_run_is_restored_without_run_details(self):
        data = self.archive().json
        s = data["settings"]
        self.assertEqual(
            (s["threads"], s["load_threads"], s["thread_mode"], s["rf"], s["cl"]),
            (96, 48, "manual", 3, "QUORUM"),
        )
        self.assertFalse(data["calibrated"])
        self.assertEqual(data["nodes"], ["192.0.2.1"])
        self.assertEqual(data["defaults"], [])
        for key in ("reset", "keyspace", "batch"):
            self.assertNotIn(key, s)

    def test_series_and_recovered_load_restore_the_original_plan(self):
        s = self.archive(
            test=dict(
                thread_mode="shared",
                execution_mode="sweep",
                sweep_rates=[1000, 2000],
                target=2000,
                repetitions=3,
                load_threads=12,
                planned_load_threads=48,
            )
        ).json["settings"]
        self.assertEqual((s["sweep_rates"], s["repetitions"]), ([1000, 2000], 3))
        self.assertEqual((s["load_threads"], s["thread_mode"]), (48, "manual"))

    def test_calibrated_counts_are_reused_only_after_calibration(self):
        options = dict(mode="fast", threads=[1, 2, 4], seconds=15)
        auto = dict(thread_mode="automatic", calibration=options)
        done = self.archive(
            "done",
            test=auto,
            measurement=dict(thread_counts=dict(load=48, benchmark=96)),
        ).json
        self.assertTrue(done["calibrated"])
        self.assertEqual(done["settings"]["thread_mode"], "manual")
        stopped = self.archive("stopped", test=auto, measurement={}).json
        self.assertFalse(stopped["calibrated"])
        self.assertEqual(stopped["settings"]["thread_mode"], "automatic")
        self.assertEqual(stopped["settings"]["calibration"]["threads"], [1, 2, 4])

    def test_other_jobs_and_connection_modes_are_refused(self):
        for rid, changes in dict(
            record=dict(kind="recording"),
            docker=dict(connection_mode="managed"),
        ).items():
            self.assertEqual(self.archive(rid, **changes).status_code, 400)
        self.assertEqual(
            self.client.get("/api/runs/missing/settings" + IP).status_code, 400
        )

    def test_restored_settings_still_need_the_data_confirmation(self):
        settings = self.archive().json["settings"]
        store = api.IPStore(api.IP_ADAPTERS["cassandra"], self.root)
        write_json(
            store.home / "config.json",
            dict(
                engine="cassandra",
                cluster=dict(name="c", port=9042, ssh_user=""),
                nodes=[
                    dict(name=f"192.0.2.{i}", ip=f"192.0.2.{i}", host_id=str(i))
                    for i in (1, 2, 3)
                ],
                profile="p",
            ),
        )
        with patch.object(api.fresh, "approved", return_value=False):
            response = self.client.post(
                "/api/test" + IP, json={**settings, "profile": "p"}
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("nodes and keyspaces to reset", response.json["error"])
        self.assertFalse(self.job.busy())

    def test_limit(self):
        store = api.IPStore(api.IP_ADAPTERS["cassandra"], self.root)
        with patch.object(profiles, "LIMIT", 1):
            profiles.save(store, dict(name="a", settings={}))
            with self.assertRaises(LabError):
                profiles.save(store, dict(name="b", settings={}))


if __name__ == "__main__":
    unittest.main()
