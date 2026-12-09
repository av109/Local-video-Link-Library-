import asyncio
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app import bulk, main, models


class SaveBookmarkTests(unittest.TestCase):
    url = "https://example.com/watch?v=12"

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(models, DB_PATH=folder / "test.db", DATA_DIR=folder,
                                         THUMBS_DIR=folder, ensure_directories=lambda: None))
        models.init_db()

    def test_trashed_bookmark_at_each_entry_point(self):
        video_id = models.save_bookmark(url=self.url, title="Old title", duration="4:12")
        with models.db_session() as conn:
            models.soft_delete_videos(conn, [video_id])

        with patch.object(main.templates, "TemplateResponse") as render:
            asyncio.run(main.add_save(None, self.url, "Title", "", None, "", "", "", 0, ""))
            self.assertIn("Trash", render.call_args.kwargs["context"]["error"])

        job = bulk.start_bulk_job(self.url)
        self.assertEqual((job.items[0].status, job.items[0].error), ("skipped", "In Trash"))

        payload = {"url": self.url, "title": "New title", "tags": "updated", "favorite": True}
        with patch.object(main, "fetch_metadata", return_value={}):
            response = asyncio.run(main.api_add_video(payload))
        self.assertEqual(response.status_code, 200)
        with models.db_session() as conn:
            row = models.get_video_by_id(conn, video_id)
        self.assertIsNone(row["deleted_at"])
        self.assertEqual((row["title"], row["duration"], row["favorite"]), ("New title", "4:12", 1))
        with self.assertRaises(main.HTTPException) as duplicate:
            asyncio.run(main.api_add_video(payload))
        self.assertEqual(duplicate.exception.status_code, 409)

    def test_overlapping_saves_create_one_bookmark(self):
        def save(_):
            try:
                models.save_bookmark(url=self.url, title="Clip")
                return "created"
            except models.BookmarkExists:
                return "duplicate"

        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertCountEqual(pool.map(save, range(3)), ["created", "duplicate", "duplicate"])
