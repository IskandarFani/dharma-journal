import io
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from urllib.error import URLError
from urllib.parse import urlsplit

from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from PIL import Image

from articles.models import Article, ArticleImage, ArticleTranslation, Category, CategoryTranslation
from editorial_bot.dialogue import interpret
from editorial_bot.management.commands.run_editor_bot import EditorBot, Session, extract_labeled_fields
from editorial_bot.models import EditorialPreview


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

    def test_translation_draft_is_private_until_published(self):
        self.article.status = Article.Status.PUBLISHED
        self.article.save()
        self.send(f"открой {self.article.pk}")
        self.send("добавь литовскую версию")
        self.send("Dėmesys")
        self.send("Pirma pastraipa.")
        self.send("Antra pastraipa.")
        self.send("сохрани черновик")
        item = self.article.translations.get(language="lt")
        address = f"/lt/articles/{item.slug}/"
        self.assertTrue(item.is_draft)
        self.assertEqual(item.body, "Pirma pastraipa.\n\nAntra pastraipa.")
        self.assertEqual(self.client.get(address).status_code, 404)
        self.assertNotContains(self.client.get("/sitemap.xml"), address)
        self.assertNotContains(self.client.get("/lt/articles/"), address)
        self.assertNotContains(self.client.get("/ru/articles/sumi-e/"), address)
        self.send("черновики")
        self.assertIn("Dėmesys", self.client_api.send_message.call_args.args[1])
        self.send("опубликуй")
        item.refresh_from_db()
        self.assertFalse(item.is_draft, self.client_api.send_message.call_args.args[1])
        self.assertContains(self.client.get(address), "Antra pastraipa.")
        self.assertContains(self.client.get("/ru/articles/sumi-e/"), address)
        self.assertEqual(Article.objects.count(), 1)
        self.send("вернуть как было")
        self.send("да")
        self.assertEqual(self.client.get(address).status_code, 404)
        self.assertEqual(self.client.get("/ru/articles/sumi-e/").status_code, 200)

    def test_preview_of_unsaved_text_and_photos_expires(self):
        with TemporaryDirectory(dir=settings.BASE_DIR) as directory, self.settings(BASE_DIR=directory):
            self.bot.set_session(7, Session(mode="draft", data={
                "title": "Private title", "body": "Private **body**.\n\n<script>private()</script>",
                "category_id": self.article.category_id, "language": "ru",
                "photos": [{"file_id": "photo-id"}], "cover_index": 0,
            }))
            image = io.BytesIO()
            Image.new("RGB", (10, 10), "blue").save(image, "PNG")
            self.client_api.get_file.return_value = {"file_path": "photo.png"}
            self.client_api.download_file.return_value = image.getvalue()
            self.send("посмотреть статью")
            link = self.client_api.send_message.call_args.args[1].splitlines()[-1]
            path = urlsplit(link).path
            response = self.client.get(path)
            self.assertContains(response, "Private <strong>body</strong>.")
            self.assertNotContains(response, "<script>private()")
            self.assertNotContains(response, "photo-id")
            self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(self.client.get(f"{path}photo/0/")["Content-Type"], "image/webp")
            self.assertEqual(ArticleTranslation.objects.count(), 1)
            EditorialPreview.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
            self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.client.get(f"{path}photo/0/").status_code, 404)

    def test_undo_restores_text_and_cover_after_confirmation(self):
        with TemporaryDirectory(dir=settings.BASE_DIR) as directory, self.settings(MEDIA_ROOT=directory):
            for index in (1, 2):
                path = Path(directory) / f"{index}.png"
                Image.new("RGB", (8, 8)).save(path)
                ArticleImage.objects.create(article=self.article, image=path.name, order=index)
            self.article.cover_image = "1.png"
            self.article.save()
            self.send(f"открой {self.article.pk}")
            self.send("заголовок: Новое название")
            self.send("поставь второе фото на обложку")
            self.send("убери первое фото")
            self.send("сохрани правки")
            self.send("сохрани правки")
            self.send("вернуть как было")
            self.article.refresh_from_db()
            self.assertEqual(self.article.cover_image.name, "2.png")
            self.send("да")
            self.original.refresh_from_db()
            self.article.refresh_from_db()
            self.assertEqual(self.article.cover_image.name, "1.png")
            self.assertEqual(self.original.title, "Суми-э")
            self.assertEqual(self.article.images.count(), 2)

    def test_polite_requests_continue_draft_and_edit_without_colon(self):
        self.send("Здравствуйте, откройте последний черновик, пожалуйста.")
        self.assertEqual(self.bot.session(7).data["translation_id"], self.original.pk)
        self.send("Что дальше?")
        self.assertIn("Открыта статья", self.client_api.send_message.call_args.args[1])
        self.send("Поменяйте заголовок на Сделаем лучше, пожалуйста.")
        self.send("Давайте пока оставим её черновиком.")
        self.original.refresh_from_db()
        self.assertEqual(self.original.title, "Сделаем лучше")
        self.assertEqual(self.original.body, "Original text.")
        self.assertEqual(self.original.article.status, Article.Status.DRAFT)

    def test_question_and_acknowledgement_do_not_become_article_text(self):
        data = {"title": "New", "body": "Original text.", "category_id": self.article.category_id}
        self.bot.set_session(7, Session(mode="confirm_publish", data=data))
        for message in ("Спасибо большое", "Фото дошли?", "Почему не видно фото?", "Опубликуй?", "Давай пока не будем публиковать"):
            with self.subTest(message=message):
                self.send(message)
                self.assertEqual(self.bot.session(7).data["body"], "Original text.")
                self.assertEqual(Article.objects.count(), 1)

        self.send("Тут будет ещё абзац.")
        self.assertEqual(data["body"], "Original text.")
        self.assertIn("Это продолжение", self.client_api.send_message.call_args.args[1])
        self.send("И ещё сообщение.")
        self.assertEqual(data["pending_text"], "Тут будет ещё абзац.")
        self.send("Опубликуй")
        self.assertEqual(Article.objects.count(), 1)
        self.send("Да, добавь")
        self.assertEqual(data["body"], "Original text.\n\nТут будет ещё абзац.")
        self.send("Опубликуйте статью, пожалуйста.")
        self.assertTrue(ArticleTranslation.objects.filter(title="New", article__status=Article.Status.PUBLISHED).exists())

    def test_labeled_body_is_stored_once_and_followup_fields_are_not_appended(self):
        CategoryTranslation.objects.create(category=self.article.category, language="ru", title="Сокровищница", slug="treasury")
        self.send("Здравствуйте! Хочу новую статью.")
        self.send("Давайте в Сокровищницу")
        self.send("Тишина")
        self.send("Текст: Первая часть.\n\nВторая часть.")
        self.send("Язык: литовский")
        self.send("Поменяйте анонс на Короткий анонс.")
        data = self.bot.session(7).data
        self.assertEqual(data["body"], "Первая часть.\n\nВторая часть.")
        self.assertEqual(data["language"], "lt")
        self.assertEqual(data["excerpt"], "Короткий анонс.")
        self.assertEqual(data["category_id"], self.article.category_id)

    def test_unpublishing_waits_for_a_real_confirmation(self):
        self.article.status = Article.Status.PUBLISHED
        self.article.save()
        self.send(f"открой {self.article.pk}")
        self.send("Убери с сайта, пожалуйста.")
        self.send("Что дальше?")
        self.send("Да?")
        self.send("Я ещё подумаю.")
        self.assertEqual(self.bot.session(7).mode, "confirm_unpublish")
        self.article.refresh_from_db()
        self.assertEqual(self.article.status, Article.Status.PUBLISHED)
        self.send("Нет, оставь как есть")
        self.assertEqual(self.bot.session(7).mode, "edit_article")
        self.article.refresh_from_db()
        self.assertEqual(self.article.status, Article.Status.PUBLISHED)

    def test_interpreter_preserves_article_prose_and_handles_small_requests(self):
        self.assertIsNone(interpret("Во второй главе мы поговорим о том, как сохранять внимание."))
        self.assertIsNone(interpret("Когда человек задаёт вопрос?\n\nВторой абзац."))
        self.assertEqual(interpret("Можно посмотреть статью на сайте?").action, "preview")
        self.assertEqual(interpret("Все фото дошли?").action, "photos")
        self.assertEqual(interpret("Покажите мои черновики, пожалуйста.").action, "drafts")

    def test_opening_a_bare_link_is_limited_to_idle_chat(self):
        self.send("https://sanghaya.art/ru/articles/sumi-e/")
        self.assertEqual(self.bot.session(7).data["translation_id"], self.original.pk)
        self.bot.set_session(7, Session(mode="confirm_publish", data={
            "title": "New", "body": "Text.", "category_id": self.article.category_id,
        }))
        self.send("Добавь к тексту: ещё одна строка.")
        self.assertEqual(self.bot.session(7).data["body"], "Text.\n\nещё одна строка.")
