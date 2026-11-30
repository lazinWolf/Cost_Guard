"""The DB circuit breaker answers fast while Postgres is down instead of every caller waiting on a connect."""

import threading
import time
import unittest
from unittest.mock import patch

from costguard import db


class CircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        saved = (db._is_db_online, db._last_db_check, db._DB_RECHECK_INTERVAL)
        self.addCleanup(lambda: setattr_all(saved))

        def setattr_all(values):
            db._is_db_online, db._last_db_check, db._DB_RECHECK_INTERVAL = values

        db._is_db_online, db._last_db_check, db._DB_RECHECK_INTERVAL = True, 0.0, 0.2
        self.calls = 0

        def slow_failing_connect():
            self.calls += 1
            time.sleep(0.3)  # a connect that fails slower than the recheck interval
            raise OSError("connection refused")

        patcher = patch.object(db.engine, "connect", side_effect=slow_failing_connect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_slow_failed_probe_keeps_the_breaker_open(self):
        self.assertFalse(db.is_db_online())
        started = time.monotonic()
        self.assertFalse(db.is_db_online())
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertEqual(self.calls, 1)

    def test_concurrent_callers_probe_once(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(db.is_db_online())) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(results), 10)


if __name__ == "__main__":
    unittest.main()
