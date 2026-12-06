from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.db.models.fields.files import ImageFieldFile
from django.test import SimpleTestCase
from PIL import Image

from articles.models import Article
from articles.thumbnails import thumbnail_url


class ThumbnailTests(SimpleTestCase):
    def test_creates_webp_without_changing_original(self):
        with TemporaryDirectory(dir=settings.BASE_DIR) as directory, self.settings(MEDIA_ROOT=directory):
            root = Path(directory)
            original = root / "cover.png"
            Image.new("RGB", (1600, 800), "blue").save(original)
            image = Article(cover_image=original.name).cover_image
            self.assertIsInstance(image, ImageFieldFile)
            url = thumbnail_url(image, 320)
            self.assertEqual(thumbnail_url(image, 320), url)
            self.assertTrue(url.endswith("-320.webp"))
            with Image.open(root / url.removeprefix("/media/")) as resized:
                self.assertEqual(resized.size, (320, 160))
                self.assertEqual(resized.format, "WEBP")
            with Image.open(original) as source:
                self.assertEqual(source.size, (1600, 800))
