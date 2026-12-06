import re
from html import unescape
from urllib.parse import urlencode, urljoin

from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.html import strip_tags
from django.utils.text import Truncator

from articles.models import Article, ArticleTranslation, Category, CategoryTranslation
from articles.templatetags.markdown_extras import article_markdown
from core.i18n import get_ui_text


AVAILABLE_LANGUAGES = [
    ("ru", "RU"),
    ("en", "EN"),
    ("lt", "LT"),
]

GALLERY_LABELS = {
    "ru": {"title": "Фотографии", "previous": "Предыдущее фото", "next": "Следующее фото", "expand": "На весь экран", "close": "Закрыть"},
    "en": {"title": "Photos", "previous": "Previous photo", "next": "Next photo", "expand": "Full screen", "close": "Close"},
    "lt": {"title": "Nuotraukos", "previous": "Ankstesnė nuotrauka", "next": "Kita nuotrauka", "expand": "Visas ekranas", "close": "Uždaryti"},
}


def normalize_language(language):
    available_codes = [code for code, label in AVAILABLE_LANGUAGES]

    if language not in available_codes:
        return "ru"

    return language


def make_article_card(article, language):
    translation = article.translations.filter(language=language, is_draft=False).first()

    if not translation:
        return None

    category_translation = article.category.get_translation(language)

    return {
        "article": article,
        "translation": translation,
        "category_translation": category_translation,
    }


def get_navigation_categories(language):
    categories = (
        Category.objects.filter(is_active=True)
        .prefetch_related("translations")
        .order_by("order", "id")
    )

    navigation_categories = []

    for category in categories:
        translation = category.get_translation(language)

        if not translation:
            continue

        navigation_categories.append(
            {
                "category": category,
                "translation": translation,
            }
        )

    return navigation_categories


def make_language_links_for_article(article, current_language):
    links = []
    translations = {item.language: item for item in article.translations.all() if not item.is_draft}

    for code, label in AVAILABLE_LANGUAGES:
        translation = translations.get(code)

        if not translation:
            continue

        links.append(
            {
                "code": code,
                "label": label,
                "url": reverse("article_detail", args=[code, translation.slug]),
                "is_current": code == current_language,
            }
        )

    return links


def make_language_links_for_category(category, current_language):
    links = []

    for code, label in AVAILABLE_LANGUAGES:
        translation = category.get_translation(code)

        if translation:
            url = reverse("category_detail", args=[code, translation.slug])
        else:
            url = reverse("home", args=[code])

        links.append(
            {
                "code": code,
                "label": label,
                "url": url,
                "is_current": code == current_language,
            }
        )

    return links


def article_archive(request, language):
    language = normalize_language(language)
    navigation_categories = get_navigation_categories(language)
    categories = {item["category"].pk: item["translation"] for item in navigation_categories}
    category_slug = request.GET.get("category", "")
    category = next((item for item in categories.values() if item.slug == category_slug), None)
    query = request.GET.get("q", "")[:120].strip()

    translations = (
        ArticleTranslation.objects.filter(language=language, is_draft=False, article__status=Article.Status.PUBLISHED)
        .select_related("article")
        .order_by("-article__published_at", "-article__created_at", "-article_id")
    )
    filters = {}
    if query:
        # SQLite's case-insensitive LIKE only folds ASCII.
        translations = translations.filter(title__iregex=re.escape(query))
        filters["q"] = query
    if category:
        translations = translations.filter(article__category_id=category.category_id)
        filters["category"] = category.slug

    page = Paginator(translations, 12).get_page(request.GET.get("page"))
    language_links = []
    for code, label in AVAILABLE_LANGUAGES:
        language_filters = {"q": query} if query else {}
        if category:
            localized_category = category if code == language else category.category.get_translation(code)
            if localized_category:
                language_filters["category"] = localized_category.slug
        url = reverse("article_archive", args=[code])
        if language_filters:
            url = f"{url}?{urlencode(language_filters)}"
        language_links.append({"code": code, "label": label, "url": url, "is_current": code == language})

    return render(request, "articles/archive.html", {
        "language": language,
        "language_links": language_links,
        "navigation_categories": navigation_categories,
        "ui": get_ui_text(language),
        "query": query,
        "selected_category": category,
        "archive_filters": filters,
        "archive_page": page,
        "article_cards": [
            {"translation": item, "category_translation": categories.get(item.article.category_id)}
            for item in page
        ],
    })


def article_detail(request, language, slug):
    language = normalize_language(language)

    translation = get_object_or_404(
        ArticleTranslation.objects.select_related("article", "article__category", "article__author")
        .prefetch_related("article__images"),
        language=language,
        slug=slug,
        is_draft=False,
        article__status=Article.Status.PUBLISHED,
    )

    article = translation.article
    category_translation = article.category.get_translation(language)
    gallery_images = []
    article_images = list(article.images.all())

    if article_images:
        for article_image in article_images:
            gallery_images.append(
                {
                    "url": article_image.image.url,
                    "caption": article_image.caption,
                    "alt": article_image.caption or translation.title,
                    "image": article_image.image,
                }
            )
    elif article.cover_image:
        gallery_images.append(
            {
                "url": article.cover_image.url,
                "caption": article.cover_caption,
                "alt": translation.title,
                "image": article.cover_image,
            }
        )

    related_articles = (
        ArticleTranslation.objects.filter(
            language=language,
            is_draft=False,
            article__status=Article.Status.PUBLISHED,
            article__category=article.category,
        )
        .exclude(article_id=article.id)
        .order_by("-article__published_at", "-article__created_at", "-article_id")[:3]
    )

    ui = get_ui_text(language)
    rendered_article = article_markdown(translation.body)
    preview_image = article.cover_image or (article_images[0].image if article_images else None)
    preview_description = translation.seo_description.strip() or translation.excerpt.strip() or translation.subtitle.strip()
    description_text = unescape(strip_tags(preview_description or rendered_article["html"]))
    preview_description = Truncator(" ".join(description_text.split())).chars(180)
    canonical_url = urljoin("https://sanghaya.art/", reverse("article_detail", args=[language, translation.slug]))
    language_links = make_language_links_for_article(article, language)

    context = {
        "language": language,
        "available_languages": AVAILABLE_LANGUAGES,
        "language_links": language_links,
        "seo_alternates": [
            {"code": item["code"], "url": urljoin(canonical_url, item["url"])}
            for item in language_links
        ],
        "navigation_categories": get_navigation_categories(language),
        "ui": ui,

        "article": article,
        "translation": translation,
        "category_translation": category_translation,
        "gallery_images": gallery_images,
        "gallery_labels": GALLERY_LABELS[language],
        "related_articles": related_articles,
        "rendered_article": rendered_article,
        "article_preview": {
            "title": translation.title,
            "description": preview_description or ui["site_subtitle"],
            "url": canonical_url,
            "image": urljoin(canonical_url, preview_image.url) if preview_image else None,
        },
    }

    return render(request, "articles/article_detail.html", context)


def category_detail(request, language, slug):
    language = normalize_language(language)

    category_translation = get_object_or_404(
        CategoryTranslation.objects.select_related("category"),
        language=language,
        slug=slug,
        category__is_active=True,
    )

    category = category_translation.category

    articles = (
        Article.objects.filter(
            status=Article.Status.PUBLISHED,
            category=category,
        )
        .select_related("category", "author")
        .prefetch_related("translations", "category__translations")
    )

    article_cards = []

    for article in articles:
        card = make_article_card(article, language)

        if not card:
            continue

        article_cards.append(card)

    context = {
        "language": language,
        "available_languages": AVAILABLE_LANGUAGES,
        "language_links": make_language_links_for_category(category, language),
        "navigation_categories": get_navigation_categories(language),
        "ui": get_ui_text(language),

        "category": category,
        "category_translation": category_translation,
        "article_cards": article_cards,
    }

    return render(request, "articles/category_detail.html", context)
