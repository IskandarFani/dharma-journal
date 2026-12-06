from unittest.mock import Mock

from django.test import TestCase
from django.utils import timezone

from articles.models import Article, ArticleImage, ArticleTranslation, Category
from editorial_bot.management.commands.run_editor_bot import EditorBot, extract_labeled_fields


class ArticleEditingTests(TestCase):
    def setUp(self):
        self.client_api = Mock()
        self.bot = EditorBot.__new__(EditorBot)
        self.bot.client = self.client_api
        self.bot.sessions = {}
        self.bot.allowed_user_ids = {7}
        self.bot.save_sessions = Mock()
        self.article = Article.objects.create(category=Category.objects.create())
        self.original = ArticleTranslation.objects.create(
            article=self.article, language="ru", title="\u0421\u0443\u043c\u0438-\u044d", slug="sumi-e", body="Original text.",
        )

    def send(self, message):
        self.bot.handle_update({"message": {
            "from": {"id": 7}, "chat": {"id": 7, "type": "private"}, "text": message,
        }})

    def test_saved_draft_can_be_revised_and_published(self):
        image = ArticleImage.objects.create(article=self.article, image="articles/gallery/example.jpg")
        self.send("открой черновик про Суми")
        self.send("исправь заголовок")
        self.send("Исправленный заголовок")
        self.send("текст: Первая строка.\n\nВторая строка.")
        self.send("покажи, как выглядит")
        self.assertIn("Первая строка.", self.client_api.send_message.call_args.args[1])
        self.original.refresh_from_db()
        self.assertEqual(self.original.body, "Original text.")

        self.send("опубликуй")
        self.original.refresh_from_db()
        self.article.refresh_from_db()
        self.assertEqual(self.original.title, "Исправленный заголовок")
        self.assertEqual(self.original.body, "Первая строка.\n\nВторая строка.")
        self.assertEqual(self.original.slug, "sumi-e")
        self.assertEqual(self.article.status, Article.Status.PUBLISHED)
        self.assertIsNotNone(self.article.published_at)
        self.assertEqual(Article.objects.count(), 1)
        self.assertTrue(self.article.images.filter(pk=image.pk).exists())

    def test_published_article_can_be_saved_unpublished_and_restored(self):
        self.article.status = Article.Status.PUBLISHED
        self.article.save()
        original_date = self.article.published_at
        self.send("открой https://sanghaya.art/ru/articles/sumi-e/")
        self.send("заголовок: Новый заголовок")
        self.send("сохрани правки")
        self.original.refresh_from_db()
        self.assertEqual(self.original.title, "Новый заголовок")
        self.send(f"открой {self.article.pk}")
        self.send("сними с публикации")
        self.article.refresh_from_db()
        self.assertEqual(self.article.status, Article.Status.PUBLISHED)
        self.send("да")
        self.article.refresh_from_db()
        self.assertEqual(self.article.status, Article.Status.DRAFT)

        self.send("опубликуй")
        self.article.refresh_from_db()
        self.assertEqual(self.article.status, Article.Status.PUBLISHED)
        self.assertEqual(self.article.published_at, original_date)

    def test_language_selection_and_conflicting_edits(self):
        english = ArticleTranslation.objects.create(
            article=self.article, language="en", title="Sumi-e", slug="sumi-e", body="English text.",
        )
        self.send(f"открой {self.article.pk}")
        self.assertEqual(self.bot.session(7).mode, "choose_article")
        self.send("1")
        self.assertEqual(self.bot.session(7).data["translation_id"], english.pk)
        self.send("текст: Version in my session.")
        Article.objects.filter(pk=self.article.pk).update(updated_at=timezone.now())
        self.send("сохрани черновик")
        english.refresh_from_db()
        self.assertEqual(english.body, "English text.")
        self.assertIn("Статья изменилась", self.client_api.send_message.call_args.args[1])

    def test_multiline_labeled_text_keeps_first_line(self):
        self.assertEqual(
            extract_labeled_fields("Текст: Первая строка.\nВторая строка.\nАнонс: Коротко"),
            {"body": "Первая строка.\nВторая строка.", "excerpt": "Коротко"},
        )
