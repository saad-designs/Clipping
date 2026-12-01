"""Clips get edited while a long stream check is still running (not after it)."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from studio.store import Store
from studio.worker import Worker


class ParallelTests(unittest.TestCase):
    def test_editing_runs_during_the_stream_check(self):
        with tempfile.TemporaryDirectory() as d:
            st = Store(Path(d) / "sd")
            st.save_campaign({"name": "C"})
            w = Worker(st)
            release, edited = threading.Event(), []

            def slow_sweep(store, days, on_status):
                on_status("watching a long video")
                store.add_clip("C", str(Path(d) / "x.mp4"))       # a moment lands mid-check
                release.wait(10)                                     # ...and the check keeps going
                return {"new_clips": 1, "vods": 1, "errors": []}

            def fake_process(clip):
                edited.append((clip["id"], w.sweeping, w.status))
                st.update_clip(clip["id"], status="review")

            with mock.patch("studio.sweep.sweep", side_effect=slow_sweep), mock.patch.object(w, "process", side_effect=fake_process):
                w.start()
                for _ in range(100):
                    if edited:
                        break
                    time.sleep(0.05)
                release.set()
                w.stop()
            self.assertTrue(edited, "the clip wasn't edited while the check was running")
            self.assertTrue(edited[0][1])                              # the check was still going
            self.assertIn("watching a long video", edited[0][2])     # and the dashboard said so


if __name__ == "__main__":
    unittest.main()
