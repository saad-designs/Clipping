"""The whole folder copied to another laptop: saved file paths still lead to the files."""
import json
import tempfile
import unittest
from pathlib import Path

from studio.store import Store


class MoveTests(unittest.TestCase):
    def test_paths_from_the_old_laptop_are_fixed(self):
        with tempfile.TemporaryDirectory() as d:
            new = Path(d) / "Clipping"
            st = Store(new / "studio_data")
            (new / "studio_data" / "clips" / "a.mp4").write_bytes(b"x")
            (new / "Campaigns" / "Gabby" / "review").mkdir(parents=True)
            (new / "Campaigns" / "Gabby" / "review" / "a.mp4").write_bytes(b"x")
            cid = st.add_clip("Gabby", r"D:\Saad Things\Clipping\studio_data\clips\a.mp4")
            st.update_clip(cid, out_path=r"D:\Saad Things\Clipping\Campaigns\Gabby\review\a.mp4")
            gone = st.add_clip("Gabby", r"D:\Old\studio_data\clips\missing.mp4")
            c = st.save_campaign({"name": "Gabby"})
            (st.campaign_dir(c["slug"]) / "logo.png").write_bytes(b"x")
            f = st.campaign_dir(c["slug"]) / "campaign.json"
            f.write_text(json.dumps({**c, "logo_path": rf"D:\Old\studio_data\campaigns\{c['slug']}\logo.png"}), encoding="utf-8")
            st.db.close()

            st = Store(new / "studio_data")
            self.assertEqual(Path(st.clip(cid)["src_path"]), new / "studio_data" / "clips" / "a.mp4")
            self.assertEqual(Path(st.clip(cid)["out_path"]), new / "Campaigns" / "Gabby" / "review" / "a.mp4")
            self.assertIn("missing.mp4", st.clip(gone)["src_path"])          # not here either: left alone
            self.assertTrue(Path(st.campaign("Gabby")["logo_path"]).exists())
            self.assertEqual(st.relocate(), 0)
            st.db.close()


if __name__ == "__main__":
    unittest.main()
