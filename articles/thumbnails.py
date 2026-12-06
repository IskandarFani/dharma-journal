from hashlib import sha256
from io import BytesIO

from django.core.files.base import ContentFile
from PIL import Image, ImageOps


def webp_preview(source, width):
    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
        image.thumbnail((width, width * 2), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.save(buffer, format="WEBP", quality=78, method=4)
        return buffer.getvalue()


def thumbnail_url(image, width):
    if not image:
        return ""
    storage = image.storage
    digest = sha256(image.name.encode()).hexdigest()[:24]
    name = f"thumbnails/{digest}-{width}.webp"
    try:
        if not storage.exists(name):
            with storage.open(image.name, "rb") as source:
                content = webp_preview(source, width)
            saved_name = storage.save(name, ContentFile(content))
            if saved_name != name and storage.exists(name):
                storage.delete(saved_name)
            else:
                name = saved_name
        return storage.url(name)
    except (OSError, ValueError, Image.DecompressionBombError):
        return image.url
