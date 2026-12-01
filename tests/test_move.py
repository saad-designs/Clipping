"""Approve / Mark posted while a browser still has the video open (Windows: WinError 32)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import worker


class MoveTests(unittest.TestCase):
    def test_retries_while_the_file_is_held(self):
        with tempfile.TemporaryDirectory() as d:
            src, dest = Path(d) / "a.mp4", Path(d) / "b.mp4"
            src.write_bytes(b"video")
            real = worker.shutil.move
            calls = []

            def flaky(s, t):
                calls.append(1)
                if len(calls) < 3:
                    raise PermissionError(32, "being used by another process")
                return real(s, t)
            with mock.patch.object(worker.shutil, "move", side_effect=flaky), mock.patch.object(worker.time, "sleep"):
                worker.move_file(src, dest)
            self.assertEqual((len(calls), dest.read_bytes(), src.exists()), (3, b"video", False))

    def test_still_held_copies_and_cleans_up_later(self):
        with tempfile.TemporaryDirectory() as d:
            src, dest = Path(d) / "a.mp4", Path(d) / "b.mp4"
            src.write_bytes(b"video")
            worker._leftovers.clear()
            with mock.patch.object(worker.shutil, "move", side_effect=PermissionError(32, "held")), \
                    mock.patch.object(worker.time, "sleep"):
                worker.move_file(src, dest)
            self.assertEqual(dest.read_bytes(), b"video")              # the clip is where it should be
            self.assertEqual(worker._leftovers, [src])                 # the original goes on a later try
            other = Path(d) / "c.mp4"
            other.write_bytes(b"x")
            worker.move_file(other, Path(d) / "d.mp4")
            self.assertFalse(src.exists())
            self.assertEqual(worker._leftovers, [])


if __name__ == "__main__":
    unittest.main()
