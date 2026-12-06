from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path

from articles.views import article_archive, article_detail, category_detail
from core.discovery import robots_txt, sitemap_xml
from core.views import about, home, issue_detail, subscribe
from editorial_bot.preview import editorial_preview, editorial_preview_photo


admin.site.site_header = "Sanghaya Editorial"
admin.site.site_title = "Sanghaya"
admin.site.index_title = "Editorial dashboard"


urlpatterns = [
    path("admin/", admin.site.urls),
    path("robots.txt", robots_txt, name="robots"),
    path("sitemap.xml", sitemap_xml, name="sitemap"),
    path("preview/<slug:token>/", editorial_preview, name="editorial_preview"),
    path("preview/<slug:token>/photo/<int:index>/", editorial_preview_photo, name="editorial_preview_photo"),
    path("", home, {"language": "ru"}, name="home_default"),
    path("<str:language>/", home, name="home"),
    path("<str:language>/about/", about, name="about"),
    path("<str:language>/subscribe/", subscribe, name="subscribe"),
    path("<str:language>/issues/<slug:slug>/", issue_detail, name="issue_detail"),
    path("<str:language>/articles/", article_archive, name="article_archive"),
    path("<str:language>/articles/<slug:slug>/", article_detail, name="article_detail"),
    path("<str:language>/categories/<slug:slug>/", category_detail, name="category_detail"),
]


if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
