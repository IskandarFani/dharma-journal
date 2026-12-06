from xml.etree import ElementTree

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from articles.models import Article, ArticleImage, ArticleTranslation, Category, CategoryTranslation
from articles.templatetags.markdown_extras import article_markdown


class ArticleContentsTests(SimpleTestCase):
    def test_contents_skip_empty_headings_and_link_to_unique_sections(self):
        title = "\u012e\u017eadas"
        result = article_markdown(
            f"# Article title\n\n## **{title}**\n\n## {title}\n\n"
            "## \n\n### Wisdom & compassion\n\n## Practice\n\n## Sources"
        )

        sections = result["sections"]
        self.assertEqual(
            [section["title"] for section in sections],
            ["Wisdom & compassion", "Practice", "Sources"],
        )
        ids = [section["id"] for section in sections]
        self.assertEqual(len(set(ids)), 3)
        self.assertIn('id="įžadas_1"', result["html"])
        for section_id in ids:
            self.assertIn(f'id="{section_id}"', result["html"])

    def test_interview_speaker_labels_do_not_create_contents(self):
        result = article_markdown(("## Jacob\n\nQuestion.\n\n## Teacher\n\nAnswer.\n\n") * 4)
        self.assertEqual(result["sections"], [])
        self.assertEqual(result["html"].count(">Jacob</h2>"), 4)

    def test_short_article_has_no_contents(self):
        result = article_markdown("## One\n\nFirst.\n\n### Two\n\nSecond.")

        self.assertEqual(result["sections"], [])
        self.assertIn("<p>Second.</p>", result["html"])


class PublicArticlesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.objects.create()
        cls.other_category = Category.objects.create()
        CategoryTranslation.objects.create(category=cls.category, language="ru", slug="practice", title="Practice")
        CategoryTranslation.objects.create(category=cls.category, language="lt", slug="praktika", title="Praktika")
        CategoryTranslation.objects.create(category=cls.other_category, language="ru", slug="culture", title="Culture")

    def create_article(self, slug, title, *, language="ru", category=None, status=Article.Status.PUBLISHED, **fields):
        article = Article.objects.create(category=category or self.category, status=status)
        return ArticleTranslation.objects.create(
            article=article, language=language, slug=slug, title=title,
            body="A **formatted** first paragraph.", **fields,
        )

    def test_archive_filters_published_articles_by_title_language_and_category(self):
        title = "\u0414\u0445\u0430\u0440\u043c\u0430 (1)"
        self.create_article("correct", title)
        self.create_article("other-category", title, category=self.other_category)
        self.create_article("draft", title, status=Article.Status.DRAFT)
        self.create_article("lithuanian", title, language="lt")
        self.create_article("without-brackets", title.replace("(1)", "1"))

        response = self.client.get(reverse("article_archive", args=["ru"]), {"q": title.upper(), "category": "practice"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item.slug for item in response.context["archive_page"]], ["correct"])
        self.assertIn("category=praktika", response.context["language_links"][2]["url"])

    def test_archive_paginates_and_preserves_filters(self):
        for index in range(13):
            self.create_article(f"test-{index}", f"Article {index}")
        path = reverse("article_archive", args=["ru"])

        response = self.client.get(path, {"q": "article", "category": "practice"})
        self.assertContains(response, 'href="?q=article&amp;category=practice&amp;page=2"')
        self.assertEqual(len(response.context["archive_page"].object_list), 12)
        response = self.client.get(path, {"q": "article", "category": "practice", "page": 2})
        self.assertEqual(len(response.context["archive_page"].object_list), 1)

    def test_article_preview_uses_its_url_and_gallery_fallback(self):
        translation = self.create_article("example", 'Example & "title"')
        ArticleImage.objects.create(article=translation.article, image="articles/gallery/example.jpg")

        response = self.client.get(reverse("article_detail", args=["ru", "example"]))

        self.assertContains(response, '<meta property="og:title" content="Example &amp; &quot;title&quot;">')
        self.assertContains(response, '<meta property="og:type" content="article">')
        self.assertContains(response, '<link rel="canonical" href="https://sanghaya.art/ru/articles/example/">')
        self.assertContains(response, '<meta property="og:description" content="A formatted first paragraph.">')
        self.assertContains(response, '<meta property="og:image" content="https://sanghaya.art/media/articles/gallery/example.jpg">')
        self.assertNotContains(response, 'property="og:image:width"')

    def test_article_preview_uses_default_image_without_photos(self):
        self.create_article("example", "Example", excerpt="Article summary")
        response = self.client.get(reverse("article_detail", args=["ru", "example"]))

        self.assertContains(response, '<meta property="og:description" content="Article summary">')
        self.assertContains(response, '<meta property="og:image" content="https://sanghaya.art/static/core/sanghaya-preview.jpg">')


    def test_discovery_uses_published_localized_urls(self):
        ru = self.create_article("example", "Example")
        ArticleTranslation.objects.create(
            article=ru.article, language="lt", slug="pavyzdys", title="Pavyzdys", body="Example.",
        )
        self.create_article("hidden", "Hidden", status=Article.Status.DRAFT)

        article = self.client.get(reverse("article_detail", args=["ru", "example"]))
        self.assertContains(article, '<link rel="alternate" hreflang="lt" href="https://sanghaya.art/lt/articles/pavyzdys/">')
        self.assertNotContains(article, '<link rel="alternate" hreflang="en"')
        self.assertEqual([item["code"] for item in article.context["language_links"]], ["ru", "lt"])
        robots = self.client.get("/robots.txt")
        self.assertContains(robots, "Sitemap: https://sanghaya.art/sitemap.xml")
        self.assertTrue(robots["Content-Type"].startswith("text/plain"))

        sitemap = self.client.get("/sitemap.xml")
        self.assertTrue(sitemap["Content-Type"].startswith("application/xml"))
        root = ElementTree.fromstring(sitemap.content)
        urls = {item.text for item in root.findall(".//{*}loc")}
        self.assertIn("https://sanghaya.art/ru/articles/example/", urls)
        self.assertIn("https://sanghaya.art/lt/articles/pavyzdys/", urls)
        self.assertNotIn("https://sanghaya.art/ru/articles/hidden/", urls)

    def test_home_selects_featured_article_from_the_requested_language(self):
        unrelated = self.create_article("featured", "Featured")
        Article.objects.filter(pk=unrelated.article_id).update(is_featured=True)
        available = self.create_article("pavyzdys", "Pavyzdys", language="lt")
        response = self.client.get(reverse("home", args=["lt"]))
        self.assertEqual(response.context["featured_card"]["translation"], available)

    def test_additional_gallery_images_are_loaded_only_on_demand(self):
        item = self.create_article("gallery", "Gallery")
        ArticleImage.objects.create(article=item.article, image="articles/gallery/one.jpg", order=1)
        ArticleImage.objects.create(article=item.article, image="articles/gallery/two.jpg", order=2)
        response = self.client.get(reverse("article_detail", args=["ru", "gallery"]))
        self.assertContains(response, 'src="/media/articles/gallery/one.jpg"')
        self.assertContains(response, 'data-src="/media/articles/gallery/two.jpg"')
        self.assertNotContains(response, ' src="/media/articles/gallery/two.jpg"')
