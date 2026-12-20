"""Explicit probe observations control outcomes and stored measurements."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-explicit-probe-causes-")

import unittest

from spendguard import reliability


class ExplicitProbeCauseTests(unittest.TestCase):
    def test_empty_outcome_causes_are_authoritative(self):
        result = {"causes": [], "lanes": {"explicit-cause-lane": {"reachable": False}}}
        reliability.sweep_outcome(result)
        self.assertEqual((result["outcome"], result["partial"], result["exit_code"], result["label"]),
                         ("UNREVIEWED", True, 1, "UNREVIEWED"))

    def test_unreviewed_probe_does_not_replace_health(self):
        resource = "explicit-cause-persistence"
        reliability._persist_health({"lanes": {resource: {"reachable": False}}, "metered": {}})
        db = reliability._health_db()
        before = db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (resource,)).fetchone()
        cause = {"kind": "unreviewed", "source": "lane_auth", "reason": "auth observation failed"}
        reliability._persist_health({"lanes": {resource: {"reachable": True, "causes": [cause]}}, "metered": {}})
        self.assertEqual(db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (resource,)).fetchone(), before)
        reliability._persist_health({"causes": [], "lanes": {resource: {"reachable": True}}, "metered": {}})
        self.assertEqual(db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (resource,)).fetchone(), before)


if __name__ == "__main__":
    suite = unittest.TestSuite(ExplicitProbeCauseTests(name) for name in (
        "test_empty_outcome_causes_are_authoritative", "test_unreviewed_probe_does_not_replace_health"))
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
