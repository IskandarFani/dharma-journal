from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.error import URLError

from django.conf import settings
from django.core.files import File
from PIL import Image

from articles.models import ArticleImage


MAX_PHOTOS = 24
IMAGE_EXTENSIONS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}


class PhotoDownloadError(Exception):
    def __init__(self, index):
        self.index = index


def current_photos(data):
    if "photos" not in data:
        file_ids = data.get("photo_file_ids") or ([data["photo_file_id"]] if data.get("photo_file_id") else [])
        data["photos"] = [{"file_id": file_id} for file_id in file_ids]
    return data["photos"]


def saved_photos(article):
    photos = [
        {"id": item.pk, "path": item.image.name, "caption": item.caption}
        for item in article.images.all() if item.image
    ]
    cover = article.cover_image.name
    cover_index = next((i for i, item in enumerate(photos) if item["path"] == cover), None)
    if cover and cover_index is None:
        # Earlier versions stored a second copy of the first gallery image as the cover.
        cover_index = next((
            i for i, item in enumerate(photos)
            if PurePosixPath(item["path"]).name == PurePosixPath(cover).name
        ), None)
        if cover_index is None:
            photos.insert(0, {"path": cover, "caption": article.cover_caption})
            cover_index = 0
    return photos, cover_index or 0


@contextmanager
def prepare_photos(client, photos):
    if not any("file_id" in photo for photo in photos):
        yield {}
        return
    with TemporaryDirectory(prefix="sanghaya-photos-", dir=settings.BASE_DIR) as directory:
        prepared = {}
        for index, photo in enumerate(photos, 1):
            if "file_id" not in photo or photo["file_id"] in prepared:
                continue
            file_id = photo["file_id"]
            try:
                remote_file = client.get_file(file_id)["file_path"]
                path = Path(directory) / str(index)
                path.write_bytes(client.download_file(remote_file))
                with Image.open(path) as image:
                    extension = IMAGE_EXTENSIONS[image.format]
                    image.verify()
            except (OSError, URLError, RuntimeError, ValueError, KeyError, Image.DecompressionBombError) as exc:
                raise PhotoDownloadError(index) from exc
            prepared[file_id] = (path, extension)
        yield prepared


@contextmanager
def track_photo_writes():
    saved_files = []
    try:
        yield saved_files
    except Exception:
        for storage, name in saved_files:
            storage.delete(name)
        raise


def save_gallery(article, photos, cover_index, slug, prepared, saved_files):
    old_images = {item.pk: item for item in article.images.all()}
    ordered = photos[:]
    if ordered:
        ordered.insert(0, ordered.pop(cover_index))
    kept = []
    for position, photo in enumerate(ordered, 1):
        item = old_images.get(photo.get("id"))
        if item is None:
            item = ArticleImage(article=article, caption=photo.get("caption", ""))
            if "file_id" in photo:
                path, extension = prepared[photo["file_id"]]
                with path.open("rb") as source:
                    item.image.save(f"{slug}-{position}{extension}", File(source), save=False)
                saved_files.append((item.image.storage, item.image.name))
            else:
                item.image = photo["path"]
        if item.pk is None or item.order != position:
            item.order = position
            item.save()
        kept.append(item)

    article.images.exclude(pk__in=[item.pk for item in kept]).delete()
    article.cover_image = kept[0].image.name if kept else None
    article.cover_caption = kept[0].caption if kept else ""
    article.save(update_fields=["cover_image", "cover_caption"])
