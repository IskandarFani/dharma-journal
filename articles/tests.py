from django.test import SimpleTestCase

from articles.templatetags.markdown_extras import article_markdown


class ArticleContentsTests(SimpleTestCase):
    def test_contents_skip_empty_headings_and_link_to_unique_sections(self):
        title = "\u012e\u017eadas"
        result = article_markdown(
            f"# Article title\n\n## **{title}**\n\n## {title}\n\n"
            "## \n\n### Wisdom & compassion"
        )

        sections = result["sections"]
        self.assertEqual(
            [section["title"] for section in sections],
            [title, title, "Wisdom & compassion"],
        )
        ids = [section["id"] for section in sections]
        self.assertEqual(len(set(ids)), 3)
        for section_id in ids:
            self.assertIn(f'id="{section_id}"', result["html"])

    def test_short_article_has_no_contents(self):
        result = article_markdown("## One\n\nFirst.\n\n### Two\n\nSecond.")

        self.assertEqual(result["sections"], [])
        self.assertIn("<p>Second.</p>", result["html"])
