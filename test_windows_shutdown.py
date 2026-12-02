import unittest
from windows_shutdown import ShutdownController, options, ShutdownSettingsStore, local_write_allowed, shutdown_heartbeat_keys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.settings = options({"windows_shutdown": {"enabled": True, "dry_run": False}})
        self.controller = ShutdownController(self.settings, lambda: self.calls.append(True))

    def tick(self, now, **kw):
        args = dict(connected=True, fresh=True, battery=20, voltage=0, ac_threshold=80, now=now)
        args.update(kw)
        self.controller.update(**args)

    def test_persistence_countdown_and_latch(self):
        self.tick(0)
        self.tick(119)
        self.assertEqual(self.calls, [])
        self.tick(120)
        self.tick(180)
        self.assertEqual(self.calls, [True])

    def test_restoration_cancels(self):
        self.tick(0)
        self.tick(100, voltage=120)
        self.tick(120)
        self.assertEqual(self.calls, [])
        self.tick(240)
        self.assertEqual(self.calls, [True])

    def test_invalid_and_stale_cancel(self):
        for bad in (dict(fresh=False), dict(connected=False), dict(battery=None), dict(voltage=None)):
            self.controller = ShutdownController(self.settings, lambda: self.calls.append(True))
            self.tick(0)
            self.tick(119, **bad)
            self.tick(120)
            self.assertEqual(self.calls, [])

    def test_dry_run(self):
        self.settings["dry_run"] = True
        self.tick(0)
        self.tick(120)
        self.assertEqual(self.calls, [])
        self.assertIn("Dry run", self.controller.status)

    def test_disabled_default(self):
        self.controller = ShutdownController(options({}), lambda: self.calls.append(True))
        self.tick(0)
        self.tick(120)
        self.assertEqual(self.calls, [])

    def test_river2_shutdown_heartbeat_fields(self):
        self.assertEqual(shutdown_heartbeat_keys(SimpleNamespace(f32_show_soc=9.4)), {"battery"})
        self.assertEqual(shutdown_heartbeat_keys(SimpleNamespace(ac_in_vol=0)), {"inverter"})
        self.assertEqual(shutdown_heartbeat_keys(SimpleNamespace(f32_show_soc=None, soc=9)), set())
        self.assertEqual(shutdown_heartbeat_keys(SimpleNamespace(watts_in_sum=20)), set())

    def test_reconfigure_resets_countdown(self):
        self.tick(0)
        self.controller.reconfigure(dict(self.settings, threshold_percent=25))
        self.tick(120)
        self.assertEqual(self.calls, [])
        self.tick(240)
        self.assertEqual(self.calls, [True])

    def test_countdown_event_is_stable_and_cancels_on_ac_return(self):
        self.tick(0, battery=9.4)
        self.tick(60, battery=9.4)
        first = self.controller.countdown
        self.assertEqual(first["remaining_seconds"], 60)
        self.tick(65, battery=9.4)
        self.assertEqual(self.controller.countdown["id"], first["id"])
        self.tick(66, voltage=120)
        self.assertIsNone(self.controller.countdown)
        self.tick(70, battery=9.4)
        self.tick(130, battery=9.4)
        self.assertNotEqual(self.controller.countdown["id"], first["id"])

    def test_dry_run_countdown_is_visible_but_flagged_in_settings(self):
        self.controller.reconfigure(dict(self.settings, dry_run=True))
        self.tick(0, battery=9.4)
        self.tick(60, battery=9.4)
        self.assertIsNotNone(self.controller.countdown)
        self.assertTrue(self.controller.settings["dry_run"])

    def test_local_only(self):
        headers = {"host":"localhost:5005", "origin":"http://localhost:5005", "x-upsflow-local":"1"}
        self.assertTrue(local_write_allowed(("127.0.0.1", 1234), headers))
        self.assertFalse(local_write_allowed(("192.168.1.2", 1234), headers))
        self.assertFalse(local_write_allowed(("127.0.0.1", 1234), dict(headers, origin="http://evil.example")))
        self.assertFalse(local_write_allowed(("127.0.0.1", 1234), dict(headers, host="evil.example")))
        self.assertFalse(local_write_allowed(("127.0.0.1", 1234), dict(headers, **{"x-forwarded-for":"192.168.1.2"})))

    def test_persistence(self):
        with TemporaryDirectory() as directory:
            store = ShutdownSettingsStore(Path(directory) / "settings.json")
            self.assertFalse(store.load({})["enabled"])
            store.save(self.settings)
            self.assertEqual(store.load({}), self.settings)

    def test_invalid_config(self):
        with self.assertRaises(ValueError):
            options({"windows_shutdown": {"enabled": "false"}})


if __name__ == "__main__":
    unittest.main()
