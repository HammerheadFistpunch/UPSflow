import unittest
from windows_shutdown import ShutdownController, options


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

    def test_invalid_config(self):
        with self.assertRaises(ValueError):
            options({"windows_shutdown": {"enabled": "false"}})


if __name__ == "__main__":
    unittest.main()
