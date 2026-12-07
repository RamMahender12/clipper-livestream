import tempfile
import unittest
from pathlib import Path

from clipper import config, guardrails, pipeline, uploads
from clipper.db import DB


class UploadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = DB(Path(tmp.name) / "t.db")
        self.addCleanup(self.db.conn.close)
        self.cfg = {**config.DEFAULTS, "paths": {**config.DEFAULTS["paths"], "data_dir": tmp.name}}

    def test_moments_are_clamped_and_never_overlap(self):
        m = lambda a, b, s: {"start": a, "end": b, "score": s, "why": ""}  # noqa: E731
        got = uploads.clean_moments([m(0, 200, 9), m(30, 70, 8), m(100, 105, 10), m(290, 400, 7)], 300, 5, 60)
        self.assertEqual([(x["start"], x["end"]) for x in got], [(0, 60), (290, 300)])

    def test_save_only_is_never_processed(self):
        from io import BytesIO
        from unittest import mock

        with mock.patch.object(uploads.tools, "video_size"), mock.patch.object(uploads.tools, "duration", return_value=60):
            uploads.save(self.db, self.cfg, BytesIO(b"x"), 1, "v.mp4", "save", 5, 60, "")
        self.assertEqual(self.db.one("SELECT status FROM uploads")["status"], "saved")

    def finish(self, mode, own_hook=True, source="claude"):
        self.db.insert("uploads", name="v.mp4", path=f"{mode}.mp4", mode=mode, created_at=0)
        cid = self.db.insert("clips", channel="uploads", source=f"{mode}.mp4", status="rendering",
                             ai_notes=f'{{"source": "{source}"}}', created_at=0, updated_at=0)
        pipeline.check_and_finish(self.db, {**self.cfg, "drive": {}}, cid, own_hook)
        return self.db.one("SELECT status FROM clips WHERE id = ?", (cid,))["status"]

    def test_auto_posts_and_approve_waits(self):
        self.assertEqual(self.finish("auto"), "approved")
        self.assertEqual(self.finish("approve"), "ready")

    def test_auto_still_holds_filler_and_your_rerenders(self):
        self.assertEqual(self.finish("auto", source="template"), "ready")
        self.assertEqual(self.finish("auto", own_hook=False), "ready")

    def test_never_exported_and_never_expired(self):
        ch = config.channel(self.cfg, "uploads")
        clip = {"status": "approved"}
        self.assertFalse(guardrails.can_post(self.cfg, ch, clip, "export")[0])
        self.assertTrue(guardrails.can_post(self.cfg, ch, clip, "youtube")[0])
        from clipper import autoapprove

        self.db.insert("clips", channel="uploads", status="ready", created_at=0, updated_at=0)
        self.db.insert("clips", channel="uploads", status="queued", created_at=0, updated_at=0)
        self.assertEqual(autoapprove.expire_stale(self.db, self.cfg), [])
        self.assertEqual(pipeline.drop_stale(self.db, self.cfg), 0)


if __name__ == "__main__":
    unittest.main()
