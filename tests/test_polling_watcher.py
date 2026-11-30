"""PollingStableWatcher companions run in a background thread."""
import threading
import unittest
from unittest.mock import patch

from opticstream.utils import polling_watcher
from opticstream.utils.polling_watcher import PollingStableWatcher


class CompanionTests(unittest.TestCase):
    def watcher(self, discover, poll_interval=1):
        return PollingStableWatcher(discover_candidates=discover, candidate_key=str,
                                    fingerprint=str, process=lambda c: 0,
                                    poll_interval=poll_interval, stability_seconds=0)

    def test_companions_run_while_main_watcher_is_busy(self):
        companion_ran = threading.Event()
        seen = {}

        def busy_main_discover():
            # Simulates a long main pass: returns only once the companion has run
            # (or after a timeout if companions were serialized behind it).
            seen["companion_during_main"] = companion_ran.wait(timeout=5)
            polling_watcher._shutdown_requested = True
            return []

        def broken_companion_discover():
            companion_ran.set()
            raise ValueError("bad companion")

        with patch.object(polling_watcher.signal, "signal"):
            self.watcher(busy_main_discover).run(self.watcher(broken_companion_discover))
        self.assertTrue(seen["companion_during_main"])


if __name__ == "__main__":
    unittest.main()
