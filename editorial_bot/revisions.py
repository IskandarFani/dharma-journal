from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from articles.models import Article, ArticleImage, ArticleTranslation, Author, Category
from editorial_bot.models import EditorialRevision


TEXT_FIELDS = ("title", "subtitle", "excerpt", "body", "seo_title", "seo_description", "is_draft")


def remember_revision(article, item, expected_update):
    return EditorialRevision.objects.update_or_create(article=article, defaults={
        "language": item.language,
        "saved_at": timezone.now(),
        "article_updated_at": expected_update,
        "content": {
            "text": {name: getattr(item, name) for name in TEXT_FIELDS},
            "category_id": article.category_id,
            "author_id": article.author_id,
            "status": article.status,
            "published_at": article.published_at.isoformat() if article.published_at else None,
            "gallery": list(article.images.values("image", "caption", "order")),
            "cover": article.cover_image.name,
            "cover_caption": article.cover_caption,
        },
    })[0]


@transaction.atomic
def restore_revision(article_id, expected_stamp, expected_update):
    revision = EditorialRevision.objects.filter(article_id=article_id).first()
    if not revision or revision.saved_at.isoformat() != expected_stamp:
        return None
    item = ArticleTranslation.objects.select_related("article").filter(article_id=article_id, language=revision.language).first()
    if not item:
        return None
    article = item.article
    data = revision.content
    if not Category.objects.filter(pk=data["category_id"]).exists():
        return None
    gallery = data["gallery"]
    images = {photo["image"] for photo in gallery if photo["image"]}
    if data["cover"]:
        images.add(data["cover"])
    if any(not article.cover_image.storage.exists(name) for name in images):
        return None
    changed = Article.objects.filter(pk=article_id, updated_at=expected_update).update(updated_at=timezone.now())
    if not changed:
        return None
    previous = remember_revision(article, item, timezone.now())
    article.category_id = data["category_id"]
    article.author_id = Author.objects.filter(pk=data["author_id"]).values_list("pk", flat=True).first()
    article.status = data["status"]
    article.published_at = parse_datetime(data["published_at"]) if data["published_at"] else None
    article.save(update_fields=["category", "author", "status", "published_at", "updated_at"])
    previous.article_updated_at = article.updated_at
    previous.save(update_fields=["article_updated_at"])
    article.images.all().delete()
    ArticleImage.objects.bulk_create(
        ArticleImage(article=article, **photo) for photo in gallery
    )
    article.cover_image = data["cover"]
    article.cover_caption = data["cover_caption"]
    article.save(update_fields=["cover_image", "cover_caption"])
    for name, value in data["text"].items():
        setattr(item, name, value)
    item.save(update_fields=TEXT_FIELDS)
    return item
