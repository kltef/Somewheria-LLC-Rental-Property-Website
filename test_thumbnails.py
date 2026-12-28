import offline_test_env  # noqa: F401  (must precede app imports)
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
from werkzeug.datastructures import FileStorage

from somewheria_app.config import AppConfig
from somewheria_app.services.properties import PropertyService, UploadValidationError
from somewheria_app.services.sql_storage import SqlStorageService
from somewheria_app.services.storage import FileStorageService

A, B = "https://s3.example.com/p1/a.jpg", "https://s3.example.com/p1/b.jpg"


class ThumbnailTestCase(unittest.TestCase):
    storage_class = FileStorageService

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = AppConfig()
        self.config.thumbnails_file = Path(tmp.name) / "thumbs.json"
        self.config.sqlite_file = Path(tmp.name) / "db.sqlite3"
        self.config.upload_dir = Path(tmp.name)
        self.storage = self.storage_class(self.config)
        self.service = PropertyService(self.config, MagicMock(), storage=self.storage)
        self.service.cache = [{"id": "p1", "photos": [A, B], "thumbnail": A}]

    def test_chosen_thumbnail_shows_and_leads_gallery(self):
        self.service.set_thumbnail("p1", B, "admin@example.com")
        for record in (self.service.get_property("p1"), self.service.get_cached_properties()[0]):
            self.assertEqual(record["thumbnail"], B)
            self.assertEqual(record["photos"], [B, A])

    def test_rejects_photo_from_elsewhere(self):
        with self.assertRaises(UploadValidationError):
            self.service.set_thumbnail("p1", "https://evil.example.com/x.jpg", "a")

    def test_choice_survives_url_change_and_ignores_removed_photo(self):
        self.service.set_thumbnail("p1", B, "a")
        signed = B + "?sig=123"
        self.service.cache = [{"id": "p1", "photos": [A, signed], "thumbnail": A}]
        self.assertEqual(self.service.get_property("p1")["thumbnail"], signed)
        self.service.cache = [{"id": "p1", "photos": [A], "thumbnail": A}]
        self.assertEqual(self.service.get_property("p1")["thumbnail"], A)

    def test_upload_as_thumbnail(self):
        from somewheria_app import create_app

        buf = BytesIO()
        Image.new("RGB", (16, 9)).save(buf, format="PNG")
        buf.seek(0)
        response = MagicMock()
        response.json.return_value = {"url": "https://s3.example.com/p1/new.png"}
        app = create_app()
        with app.test_request_context(), \
                patch("somewheria_app.services.properties.requests.post", return_value=response), \
                patch.object(self.service, "trigger_background_refresh"):
            self.service.upload_image(
                "p1", FileStorage(buf, filename="x.png"), "", "a", set_as_thumbnail=True
            )
        self.assertEqual(
            self.service.get_property("p1")["thumbnail"], "https://s3.example.com/p1/new.png"
        )


class SqlThumbnailTestCase(ThumbnailTestCase):
    storage_class = SqlStorageService


if __name__ == "__main__":
    unittest.main()
