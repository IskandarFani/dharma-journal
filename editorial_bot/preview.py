import shutil
from datetime import timedelta
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace

from django.conf import settings
from django.core.files.storage import default_storage
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_deny
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from articles.models import Category
from articles.templatetags.markdown_extras import article_markdown
from articles.thumbnails import webp_preview
from articles.views import GALLERY_LABELS, get_navigation_categories
from core.discovery import SITE_ORIGIN
from core.i18n import get_ui_text
from editorial_bot.models import EditorialPreview
from editorial_bot.photos import prepare_photos


def preview_directory(token):
    return Path(settings.BASE_DIR) / ".editorial_previews" / token


def create_preview(data, language, client):
    now = timezone.now()
    expired = list(EditorialPreview.objects.filter(expires_at__lte=now).values_list("pk", flat=True))
    for token in expired:
        shutil.rmtree(preview_directory(token), ignore_errors=True)
    EditorialPreview.objects.filter(expires_at__lte=now).delete()
    token = token_urlsafe(32)
    images = data.get("preview_images", [])
    directory = preview_directory(token)
    try:
        if any("file_id" in photo for photo in images):
            with prepare_photos(client, images) as files:
                directory.mkdir(parents=True, mode=0o700)
                for index, photo in enumerate(images):
                    if "file_id" in photo:
                        path, _ = files[photo["file_id"]]
                        (directory / f"{index}.webp").write_bytes(webp_preview(path, width=960))
                        photo.pop("file_id")
                        photo["private"] = True
        preview = EditorialPreview.objects.create(
            token=token,
            expires_at=now + timedelta(hours=24),
            content={
                "language": language,
                "title": data["title"],
                "subtitle": data.get("subtitle", ""),
                "body": data["body"],
                "author": data.get("author_name") or data.get("author_display", ""),
                "category_id": data.get("category_id"),
                "images": images,
            },
        )
    except Exception:
        if directory.is_dir():
            shutil.rmtree(directory, ignore_errors=True)
        raise
    return SITE_ORIGIN + reverse("editorial_preview", args=[preview.pk])


@require_safe
@never_cache
@xframe_options_deny
def editorial_preview(request, token):
    preview = EditorialPreview.objects.filter(token=token, expires_at__gt=timezone.now()).first()
    if preview is None:
        raise Http404
    data = preview.content
    language = data["language"]
    nonce = token_urlsafe(24)
    category = Category.objects.filter(pk=data["category_id"]).first()
    images = []
    for index, item in enumerate(data["images"]):
        url = (
            reverse("editorial_preview_photo", args=[token, index])
            if item.get("private") else default_storage.url(item["path"])
        )
        images.append({"url": url, "caption": item.get("caption", ""), "alt": item.get("caption") or data["title"]})
    response = render(request, "articles/article_detail.html", {
        "language": language,
        "ui": get_ui_text(language),
        "article": SimpleNamespace(author=SimpleNamespace(name=data["author"]) if data["author"] else None),
        "translation": data,
        "category_translation": category.get_translation(language) if category else None,
        "navigation_categories": get_navigation_categories(language),
        "gallery_images": images,
        "gallery_labels": GALLERY_LABELS[language],
        "rendered_article": article_markdown(data["body"], trusted_html=False),
        "is_editorial_preview": True,
        "preview_nonce": nonce,
    })
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    response["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'self' 'nonce-{nonce}' https://cdn.tailwindcss.com; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


@require_safe
@never_cache
def editorial_preview_photo(request, token, index):
    preview = EditorialPreview.objects.filter(token=token, expires_at__gt=timezone.now()).first()
    if preview is None or not 0 <= index < len(preview.content["images"]):
        raise Http404
    photo = preview.content["images"][index]
    if not photo.get("private"):
        raise Http404
    try:
        image = (preview_directory(token) / f"{index}.webp").read_bytes()
    except OSError:
        raise Http404 from None
    response = HttpResponse(image, content_type="image/webp")
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
