import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from urllib.error import URLError

from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from PIL import Image

from articles.models import Article, ArticleImage, ArticleTranslation, Category
from editorial_bot.management.commands.run_editor_bot import EditorBot, Session, extract_labeled_fields


class ArticleEditingTests(TestCase):
    def setUp(self):
        self.client_api = Mock()
        self.bot = EditorBot.__new__(EditorBot)
        self.bot.client = self.client_api
        self.bot.sessions = {}
        self.bot.allowed_user_ids = {7}
        self.bot.save_sessions = Mock()
        self.bot.uploads = None
        self.bot.pending_writes = {}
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
        self.assertIn("Первая строка.", self.client_api.send_photo.call_args.args[2])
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

    def album(self):
        updates = [
            {"update_id": index, "message": {
                "from": {"id": 7}, "chat": {"id": 7, "type": "private"},
                "media_group_id": "album", "photo": [{"file_id": name, "file_unique_id": name}],
            }}
            for index, name in enumerate(["one", "two"], 1)
        ]
        self.assertEqual(self.bot.handle_batch(updates), 3)

    def test_album_is_acknowledged_once_and_failed_upload_can_be_retried(self):
        with TemporaryDirectory(dir=settings.BASE_DIR) as directory, self.settings(MEDIA_ROOT=directory):
            self.bot.set_session(7, Session(mode="confirm_publish", data={
                "title": "New article", "body": "Content.", "language": "lt", "category_id": self.article.category_id,
            }))
            self.album()
            self.client_api.send_message.assert_called_once()
            self.assertIn("Всего в статье: 2", self.client_api.send_message.call_args.args[1])
            self.send("поставь второе фото на обложку")
            self.send("автор: Dzeinara Arktur")
            self.send("предпросмотр")
            self.assertEqual(self.client_api.send_photo.call_args.args[1], "two")
            self.assertIn("Автор: Dzeinara Arktur", self.client_api.send_photo.call_args.args[2])

            buffer = io.BytesIO()
            Image.new("RGB", (4, 4), "white").save(buffer, format="PNG")
            content = buffer.getvalue()
            self.client_api.get_file.return_value = {"file_path": "photos/p.png"}
            self.client_api.download_file.side_effect = [content, URLError("timed out")]
            self.send("опубликуй")
            self.assertEqual(Article.objects.count(), 1)
            self.assertFalse(list(Path(directory).rglob("*.png")))
            self.assertIn("повтори загрузку", self.client_api.send_message.call_args.args[1])
            self.assertEqual(self.bot.session(7).data["body"], "Content.")

            self.client_api.download_file.side_effect = [content, content]
            previous_session = self.bot.session(7)
            self.send("повтори загрузку")
            item = ArticleTranslation.objects.get(slug="new-article", language="lt")
            self.assertEqual(item.article.status, Article.Status.PUBLISHED)
            self.assertEqual(item.article.author.name, "Dzeinara Arktur")
            images = list(item.article.images.all())
            self.assertEqual(len(images), 2)
            self.assertEqual(item.article.cover_image.name, images[0].image.name)
            self.assertEqual(len(list(Path(directory).rglob("*.png"))), 2)
            # Simulate restart after the commit but before saving the cleared session.
            self.bot.set_session(7, previous_session)
            self.send("опубликуй")
            self.assertEqual(Article.objects.count(), 2)
            self.assertEqual(self.client_api.download_file.call_count, 4)

    def test_choose_cover_and_remove_photo_in_existing_article(self):
        first, second, third = [
            ArticleImage.objects.create(article=self.article, image=f"articles/gallery/{number}.jpg", order=number)
            for number in range(1, 4)
        ]
        self.article.cover_image = "articles/1.jpg"
        self.article.save()
        self.send(f"открой {self.article.pk}")
        self.send("поставь второе фото на обложку")
        self.send("убери третье фото")
        self.send("автор: Dzeinara Arktur")
        self.send("сохрани правки")
        self.article.refresh_from_db()
        self.assertEqual(self.article.cover_image.name, "articles/1.jpg")
        self.send("сохрани правки")
        self.article.refresh_from_db()
        self.assertEqual(self.article.cover_image.name, second.image.name)
        self.assertEqual(self.article.author.name, "Dzeinara Arktur")
        self.assertEqual(list(self.article.images.values_list("pk", flat=True)), [second.pk, first.pk])
        self.assertFalse(self.article.images.filter(pk=third.pk).exists())
