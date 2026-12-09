import ast
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.models import normalize_url


class BookmarkTests(unittest.TestCase):
    def test_normalize_url(self):
        cases = {
            "HTTPS://Example.com/watch?v=12&utm_source=feed": "https://example.com/watch?v=12",
            "example.com:8000/clip/": "https://example.com:8000/clip",
            "https:///clip": "",
            "https:/clip": "",
            "https://bad host/clip": "",
            "https://example.com:bad/clip": "",
            "ftp://example.com/clip": "",
        }
        for supplied, expected in cases.items():
            with self.subTest(url=supplied):
                self.assertEqual(normalize_url(supplied), expected)

    def test_routes_registered_once(self):
        source = Path(__file__).resolve().parents[1] / "app" / "main.py"
        routes = []
        for fn in ast.parse(source.read_text(encoding="utf-8")).body:
            for decorator in getattr(fn, "decorator_list", []):
                if isinstance(decorator, ast.Call) and ast.unparse(decorator.func) in {"app.get", "app.post"}:
                    routes.append((decorator.func.attr, decorator.args[0].value))
        self.assertIn(("get", "/watch-later"), routes)
        self.assertCountEqual(routes, set(routes))

    def test_download_records_only_reported_file(self):
        from app import downloader

        with tempfile.TemporaryDirectory() as folder:
            unrelated = Path(folder, "Other 2.webm")
            unrelated.touch()
            expected = Path(folder, "Clip [12].webm")
            expected.touch()
            for reported in (None, str(expected), str(expected.with_suffix(".missing"))):
                with self.subTest(reported=reported):
                    task = downloader.DownloadTask("job", 12, "Clip", "https://example.com/clip", "best")

                    def fake_downloader(options):
                        def extract(url, download):
                            if reported:
                                options["post_hooks"][0](reported)
                        client = MagicMock()
                        client.__enter__.return_value.extract_info.side_effect = extract
                        return client

                    with patch.object(downloader, "YoutubeDL", fake_downloader), patch.object(
                        downloader, "load_config", return_value={"download_dir": folder}
                    ), patch.object(downloader, "db_session") as session:
                        downloader._run_download(task)

                    if reported == str(expected):
                        self.assertEqual(task.status, "done")
                        self.assertEqual(task.local_path, str(expected))
                        args = session.return_value.__enter__.return_value.execute.call_args.args
                        self.assertEqual(args[1][0], str(expected))
                    else:
                        self.assertEqual(task.status, "error")
                        session.assert_not_called()
