from xml.etree import ElementTree

from django.http import HttpResponse
from django.urls import reverse
from django.views.decorators.http import require_safe

from articles.models import LANGUAGE_CHOICES, Article, ArticleTranslation, CategoryTranslation
from core.models import IssueTranslation


SITE_ORIGIN = "https://sanghaya.art"


@require_safe
def robots_txt(request):
    sitemap = SITE_ORIGIN + reverse("sitemap")
    return HttpResponse(
        f"User-agent: *\nDisallow: /admin/\nDisallow: /preview/\nSitemap: {sitemap}\n",
        content_type="text/plain; charset=utf-8",
    )


@require_safe
def sitemap_xml(request):
    languages = [code for code, _ in LANGUAGE_CHOICES]
    root = ElementTree.Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")
    for code in languages:
        for route in ("home", "article_archive", "about"):
            entry = ElementTree.SubElement(root, "url")
            ElementTree.SubElement(entry, "loc").text = SITE_ORIGIN + reverse(route, args=[code])

    for route, translations in (
        ("article_detail", ArticleTranslation.objects.filter(article__status=Article.Status.PUBLISHED, is_draft=False)),
        ("category_detail", CategoryTranslation.objects.filter(category__is_active=True)),
        ("issue_detail", IssueTranslation.objects.all()),
    ):
        for code, slug in translations.filter(language__in=languages).order_by("language", "slug").values_list("language", "slug").iterator():
            entry = ElementTree.SubElement(root, "url")
            ElementTree.SubElement(entry, "loc").text = SITE_ORIGIN + reverse(route, args=[code, slug])

    return HttpResponse(
        ElementTree.tostring(root, encoding="utf-8", xml_declaration=True),
        content_type="application/xml; charset=utf-8",
    )
