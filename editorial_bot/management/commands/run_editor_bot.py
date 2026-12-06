import json
import logging
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from articles.models import Article, ArticleTranslation, Author, Category
from editorial_bot.dialogue import confirmation, interpret, normalize
from editorial_bot.models import EditorialRevision, PublicationReceipt
from editorial_bot.photos import (
    MAX_PHOTOS,
    PhotoDownloadError,
    current_photos,
    prepare_photos,
    save_gallery,
    saved_photos,
    track_photo_writes,
)
from editorial_bot.preview import create_preview
from editorial_bot.revisions import remember_revision, restore_revision


logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
TELEGRAM_FILE_API = "https://api.telegram.org/file/bot{token}/{file_path}"
MAX_MESSAGE_LENGTH = 3900
SESSION_FILE = ".editorial_bot_sessions.json"

LANGUAGE_LABELS = {
    "ru": "Russian",
    "en": "English",
    "lt": "Lithuanian",
}

EDIT_FIELDS = {
    "title": ("заголовок", "Пришлите новый заголовок.", 250),
    "subtitle": ("подзаголовок", "Пришлите новый подзаголовок.", 300),
    "excerpt": ("анонс", "Пришлите новый анонс.", None),
    "body": ("текст", "Пришлите новый текст. Продолжение можно добавить фразой «добавь к тексту: …».", None),
}

CYRILLIC_MAP = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "c",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}


@dataclass
class Session:
    mode: str = "idle"
    waiting_for: str = ""
    data: dict = field(default_factory=dict)


class TelegramClient:
    def __init__(self, token):
        self.token = token

    def call(self, method, payload=None, timeout=15):
        url = TELEGRAM_API.format(token=self.token, method=method)
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST" if payload is not None else "GET",
        )

        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))

        if not result.get("ok"):
            raise RuntimeError(result)

        return result["result"]

    def get_updates(self, offset=None, wait=25):
        payload = {"timeout": wait, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=wait + 10)

    def get_ready_updates(self, offset):
        payload = {"timeout": 0, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=5)

    def send_message(self, chat_id, text):
        for chunk in split_message(text):
            self.call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
                timeout=5,
            )

    def get_file(self, file_id):
        return self.call("getFile", {"file_id": file_id}, timeout=10)

    def send_photo(self, chat_id, photo, caption):
        return self.call("sendPhoto", {"chat_id": chat_id, "photo": photo, "caption": caption}, timeout=8)

    def download_file(self, file_path):
        url = TELEGRAM_FILE_API.format(token=self.token, file_path=file_path)
        with urllib.request.urlopen(url, timeout=15) as response:
            content = response.read(20 * 1024 * 1024 + 1)
        if len(content) > 20 * 1024 * 1024:
            raise ValueError("Telegram photo is too large")
        return content


def split_message(text):
    if len(text) <= MAX_MESSAGE_LENGTH:
        return [text]

    chunks = []
    rest = text
    while rest:
        chunk = rest[:MAX_MESSAGE_LENGTH]
        split_at = chunk.rfind("\n")
        if split_at < 1000:
            split_at = len(chunk)
        chunks.append(rest[:split_at])
        rest = rest[split_at:].lstrip()
    return chunks


def transliterate(value):
    return "".join(CYRILLIC_MAP.get(char, char) for char in value.lower())


def edit_distance(left, right, limit=2):
    if abs(len(left) - len(right)) > limit:
        return limit + 1

    previous = list(range(len(right) + 1))
    for left_index, left_char in enumerate(left, start=1):
        current = [left_index]
        row_min = current[0]
        for right_index, right_char in enumerate(right, start=1):
            cost = 0 if left_char == right_char else 1
            current.append(
                min(
                    previous[right_index] + 1,
                    current[right_index - 1] + 1,
                    previous[right_index - 1] + cost,
                )
            )
            row_min = min(row_min, current[-1])
        if row_min > limit:
            return limit + 1
        previous = current
    return previous[-1]


def fuzzy_equals(value, candidates, limit=1):
    text = normalize(value)
    if not text:
        return False

    for candidate in candidates:
        candidate = normalize(candidate)
        if text == candidate:
            return True
        if len(text) >= 4 and edit_distance(text, candidate, limit=limit) <= limit:
            return True
    return False


def contains_fuzzy_word(value, candidates, limit=1):
    words = normalize(value).split()
    for word in words:
        if fuzzy_equals(word, candidates, limit=limit):
            return True
    return False


def is_yes(value):
    return fuzzy_equals(value, {"да", "yes", "ок", "okay"}, limit=1)


def is_no(value):
    return fuzzy_equals(value, {"нет", "no", "не надо", "отмена", "отбой", "стоп", "cancel"}, limit=1)


def is_publish_command(value):
    intent = interpret(value)
    if intent:
        return intent.action == "publish"
    return bool(re.fullmatch(r"[а-яё]{8,16}[.!]*", value.casefold()) and fuzzy_equals(
        value, {"опубликовать", "опубликуй", "публикуй"}, limit=1,
    ))


def is_draft_command(value):
    intent = interpret(value)
    return bool(intent and intent.action == "save_draft")


def make_slug(title, language, current_translation=None):
    base = slugify(transliterate(title)) or "article"
    slug = base[:220].strip("-") or "article"
    candidate = slug
    counter = 2

    queryset = ArticleTranslation.objects.filter(language=language, slug=candidate)
    if current_translation is not None:
        queryset = queryset.exclude(pk=current_translation.pk)

    while queryset.exists():
        suffix = f"-{counter}"
        candidate = f"{slug[:260 - len(suffix)]}{suffix}"
        queryset = ArticleTranslation.objects.filter(language=language, slug=candidate)
        if current_translation is not None:
            queryset = queryset.exclude(pk=current_translation.pk)
        counter += 1

    return candidate


def get_editorial_author():
    return Author.objects.get_or_create(slug="editorial", defaults={"name": "Editorial"})[0]


def resolve_author(data):
    if "author_name" not in data:
        return get_editorial_author()
    name = data["author_name"]
    existing = Author.objects.filter(name__iregex=f"^{re.escape(name)}$").first()
    if existing:
        return existing
    base = slugify(transliterate(name), allow_unicode=True)[:200].strip("-") or "author"
    slug = base
    index = 2
    while Author.objects.filter(slug=slug).exists():
        slug = f"{base}-{index}"
        index += 1
    return Author.objects.create(name=name, slug=slug)


def get_categories():
    return Category.objects.filter(is_active=True).prefetch_related("translations").order_by("order", "id")


def category_title(category):
    translation = category.get_translation("ru") or category.translations.first()
    return translation.title if translation else str(category)


def article_title(article):
    translation = article.get_translation("ru") or article.translations.first()
    return translation.title if translation else str(article)


def article_url(translation):
    return f"https://sanghaya.art/{translation.language}/articles/{translation.slug}/"


def parse_language(text):
    value = normalize(text)
    if re.search(r"\b(en|eng|english|англ|англий)", value) or contains_fuzzy_word(value, {"английский", "английском"}, limit=2):
        return "en"
    if re.search(r"\b(lt|lit|lithuanian|литов)", value) or contains_fuzzy_word(value, {"литовский", "литовском"}, limit=2):
        return "lt"
    if re.search(r"\b(ru|rus|russian|рус)", value) or contains_fuzzy_word(value, {"русский", "русском"}, limit=2):
        return "ru"
    return ""


def extract_labeled_fields(text):
    fields = {}
    labels = {
        "title": r"(?:заголовок|название|title)",
        "subtitle": r"(?:подзаголовок|subtitle)",
        "excerpt": r"(?:анонс|описание|лид|excerpt|description)",
        "category": r"(?:рубрика|категория|раздел|category)",
        "language": r"(?:язык|language)",
        "body": r"(?:текст|статья|body)",
    }
    label_pattern = "|".join(f"(?P<{name}>{pattern})" for name, pattern in labels.items())
    pattern = re.compile(rf"^[ \t]*(?:{label_pattern})[ \t]*[:\-][ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
    matches = list(pattern.finditer(text))

    for index, match in enumerate(matches):
        field_name = next(name for name in labels if match.group(name) is not None)
        value = match.group(match.lastindex)

        if field_name == "body":
            next_start = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            value += text[match.end():next_start]
        value = value.strip()

        if value:
            fields[field_name] = value

    return fields


def infer_title_and_body(text):
    clean_lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    clean_lines = [
        line
        for line in clean_lines
        if normalize(line) not in {"новая статья", "создать статью", "хочу создать статью", "опубликовать статью"}
    ]

    if not clean_lines:
        return "", ""

    first_line = clean_lines[0]
    rest = "\n\n".join(clean_lines[1:]).strip()
    if len(first_line) <= 140 and rest:
        return first_line, rest
    if len(text) > 500:
        return "", text.strip()
    return "", ""


class EditorBot:
    def __init__(self, client, allowed_user_ids):
        self.client = client
        self.allowed_user_ids = set(allowed_user_ids)
        self.sessions = self.load_sessions()
        self.uploads = None
        self.pending_writes = {}
        self.pending_previews = {}

    def run(self):
        self.uploads = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sanghaya-photo")
        offset = None
        while True:
            try:
                self.finish_uploads()
                self.finish_previews()
                updates = self.client.get_updates(offset=offset, wait=1 if self.pending_writes or self.pending_previews else 25)
                if updates and updates[-1].get("message", {}).get("media_group_id"):
                    # Album items can arrive in separate polling responses.
                    album = updates[-1]["message"]["media_group_id"]
                    for _ in range(3):
                        time.sleep(0.35)
                        try:
                            new_batch = self.client.get_ready_updates(offset)
                        except (urllib.error.URLError, TimeoutError, RuntimeError):
                            break
                        more = [item for item in new_batch if item["update_id"] > updates[-1]["update_id"]]
                        if not more:
                            break
                        updates.extend(more)
                        if more[-1].get("message", {}).get("media_group_id") != album:
                            break
                offset = self.handle_batch(updates, offset)
            except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
                logger.warning("Telegram polling error: %s", type(exc).__name__)
                time.sleep(3)

    def handle_batch(self, updates, offset=None):
        index = 0
        while index < len(updates):
            update = updates[index]
            index += 1
            message = update.get("message", {})
            group = message.get("media_group_id")
            group_updates = [update]
            if group:
                while index < len(updates):
                    other = updates[index].get("message", {})
                    if (other.get("media_group_id") != group or other.get("chat") != message.get("chat")
                            or other.get("from") != message.get("from")):
                        break
                    group_updates.append(updates[index])
                    index += 1
            offset = group_updates[-1]["update_id"] + 1
            try:
                self.handle_update(update, album_messages=[item["message"] for item in group_updates] if group else None)
            except Exception as exc:
                logger.error("Telegram update failed: %s", type(exc).__name__)
                chat_id = message.get("chat", {}).get("id")
                if chat_id and message.get("chat", {}).get("type") == "private" and self.is_allowed(message.get("from", {}).get("id")):
                    try:
                        self.client.send_message(chat_id, "Не удалось выполнить действие. Текущие правки можно посмотреть командой «предпросмотр».")
                    except (urllib.error.URLError, TimeoutError, RuntimeError):
                        logger.warning("Could not send Telegram error message")
        return offset

    def session_path(self):
        return Path(settings.BASE_DIR) / SESSION_FILE

    def load_sessions(self):
        path = self.session_path()
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return {int(user_id): Session(**data) for user_id, data in raw.items()}
        except Exception:
            logger.exception("Could not load bot sessions")
            return {}

    def save_sessions(self):
        raw = {
            str(user_id): {"mode": session.mode, "waiting_for": session.waiting_for, "data": session.data}
            for user_id, session in self.sessions.items()
        }
        path = self.session_path()
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)

    def session(self, user_id):
        return self.sessions.setdefault(user_id, Session())

    def set_session(self, user_id, session):
        self.sessions[user_id] = session
        self.save_sessions()

    def reset_session(self, user_id):
        self.sessions[user_id] = Session()
        self.save_sessions()

    def is_allowed(self, user_id):
        return user_id in self.allowed_user_ids

    def handle_update(self, update, album_messages=None):
        message = update.get("message")
        if not message:
            return

        user_id = message["from"]["id"]
        chat_id = message["chat"]["id"]
        if message["chat"].get("type") != "private":
            return
        if not self.is_allowed(user_id):
            self.client.send_message(chat_id, "Доступ закрыт.")
            return

        if user_id in getattr(self, "pending_writes", {}):
            self.client.send_message(chat_id, "Сохранение ещё идёт. Сообщу, когда оно закончится.")
            return
        if user_id in getattr(self, "pending_previews", {}):
            self.client.send_message(chat_id, "Готовлю предпросмотр. Сейчас пришлю ссылку.")
            return

        text = message.get("text", "").strip()
        if text.startswith("/start") or normalize(text) in {"помощь", "help"}:
            self.client.send_message(chat_id, self.help_text())
            return

        if normalize(text) in {"отмена", "сброс", "стоп", "cancel"}:
            self.reset_session(user_id)
            self.client.send_message(chat_id, "Текущий диалог закрыт. Можно открыть сохранённую статью или начать новую.")
            return

        photos = [
            sizes[-1] for item in (album_messages or [message])
            if (sizes := item.get("photo"))
        ]
        if photos:
            self.handle_photos(user_id, chat_id, photos)
            return

        if not text:
            self.client.send_message(chat_id, "Здесь можно прислать текст или фотографию. " + self.next_step(self.session(user_id)))
            return
        self.handle_text(user_id, chat_id, text)

    def help_text(self):
        return (
            "Я помогу со статьями Sanghaya. Можно писать обычными фразами.\n\n"
            "Чтобы начать, напишите «хочу новую статью». Чтобы продолжить, напишите «открой последний черновик» "
            "или пришлите ссылку на статью.\n\n"
            "В любой момент можно спросить «что дальше?»."
        )

    def handle_text(self, user_id, chat_id, text):
        lowered = normalize(text)
        session = self.session(user_id)
        intent = interpret(text)
        action = intent.action if intent else ""

        if action in {"hello", "thanks", "status"}:
            greeting = {"hello": "Здравствуйте! ", "thanks": "Пожалуйста. "}.get(action, "")
            self.client.send_message(chat_id, greeting + self.next_step(session))
            return

        if action == "drafts":
            self.list_drafts(chat_id)
            return

        if action == "latest":
            self.list_articles(chat_id, Article.objects.all(), "Последние статьи")
            return

        if session.mode == "confirm_restore":
            if (answer := confirmation(text)) is not None:
                self.finish_restore(user_id, chat_id, session, "да" if answer else "нет")
            else:
                self.client.send_message(chat_id, "Вернуть предыдущую версию? Ответьте «да» или «нет».")
            return
        if session.mode == "choose_translation_language":
            if len(text) > 40:
                self.client.send_message(chat_id, "Сначала выберите язык перевода: русский, английский или литовский.")
                return
            language = parse_language(text)
            if language:
                self.start_translation(user_id, chat_id, session, language)
            else:
                self.client.send_message(chat_id, "На какой язык? Напишите «русский», «английский» или «литовский».")
            return
        if session.mode == "translation_draft":
            self.handle_translation(user_id, chat_id, session, text, action)
            return

        if action == "open" and session.mode in {"confirm_unpublish", "choose_article"}:
            self.client.send_message(chat_id, self.next_step(session))
            return

        if action == "new" and session.mode != "idle":
            self.client.send_message(chat_id, "У вас уже открыта статья. Можно сохранить её и начать новую.")
            return

        if session.mode == "idle" and action in {"preview", "restore"}:
            last_id = session.data.get("last_translation_id")
            last = ArticleTranslation.objects.select_related("article").filter(pk=last_id).first() if last_id else None
            if last:
                if action == "restore":
                    self.start_article_edit(user_id, chat_id, last, announce=False)
                    self.request_restore(user_id, chat_id, self.session(user_id))
                else:
                    self.start_article_edit(user_id, chat_id, last, announce=False)
                    self.send_site_preview(user_id, chat_id, self.session(user_id))
                return

        if action == "preview":
            if session.mode in {"draft", "confirm_publish", "edit_article"}:
                self.send_site_preview(user_id, chat_id, session)
            else:
                self.client.send_message(chat_id, "Сначала откройте статью или начните новую.")
            return

        if session.mode == "edit_article" and action == "restore":
            self.request_restore(user_id, chat_id, session)
            return

        if session.mode == "edit_article" and (action == "translation" or re.match(r"^(?:добавь|добавить)\s+(?:перевод|.*\bверсию\b)", lowered)):
            language = parse_language(text)
            if language:
                self.start_translation(user_id, chat_id, session, language)
            else:
                session.mode = "choose_translation_language"
                self.set_session(user_id, session)
                self.client.send_message(chat_id, "На какой язык? Напишите «русский», «английский» или «литовский».")
            return
        if action == "photos" and session.mode not in {"choose_article", "confirm_unpublish"}:
            self.load_edit_media(session)
            self.client.send_message(chat_id, self.photo_summary(session.data))
            return
        if action == "retry":
            if "retry_status" not in session.data:
                self.client.send_message(chat_id, "Нет незавершённой загрузки.")
            elif session.mode == "edit_article":
                self.save_article_edit(user_id, chat_id, session, session.data["retry_status"])
            else:
                self.create_article(user_id, chat_id, session.data["retry_status"])
            return

        if session.mode in {"draft", "confirm_publish", "edit_article"} and self.handle_media_text(user_id, chat_id, session, text):
            return

        if action == "field" and session.mode in {"draft", "confirm_publish", "edit_article"}:
            self.handle_field_request(user_id, chat_id, session, intent.value)
            return

        if action == "pause" and session.mode in {"draft", "confirm_publish", "edit_article"}:
            self.client.send_message(chat_id, "Хорошо, пока ничего не меняю. Можно продолжить правки.")
            return

        if action in {"add_text", "keep_text"} and "pending_text" in session.data:
            self.resolve_pending_text(user_id, chat_id, session, add=action == "add_text")
            return
        if "pending_text" in session.data and action in {"save", "save_draft", "publish"}:
            self.client.send_message(chat_id, "Сначала решим, что делать с последним сообщением. Напишите «добавь к тексту» или «не добавляй».")
            return

        if action == "text" and session.mode in {"draft", "confirm_publish", "edit_article"}:
            self.client.send_message(chat_id, session.data.get("body") or "Текст пока не добавлен.")
            return

        if action == "review" and session.mode in {"draft", "confirm_publish"}:
            self.show_preview(user_id, chat_id)
            return

        if session.mode in {"choose_article", "edit_article", "confirm_unpublish"}:
            self.handle_article_edit(user_id, chat_id, session, text, action)
            return

        if action in {"open", "continue"} or (session.mode == "idle" and text.startswith(("https://sanghaya.art/", "https://www.sanghaya.art/"))):
            if session.mode != "idle":
                self.client.send_message(chat_id, self.next_step(session) if action == "continue" else "Сначала сохраните текущую статью или напишите «отмена».")
            else:
                reference = intent.value if action == "open" else "последний черновик" if action == "continue" else text
                self.open_article(user_id, chat_id, reference)
            return

        direct_fields = extract_labeled_fields(text)
        if action == "new" or (session.mode == "idle" and direct_fields):
            session = Session(mode="draft", data={"language": "ru"})
            self.set_session(user_id, session)
            if action == "new":
                self.ask_next(user_id, chat_id)
                return

        if action == "question" and not direct_fields and not re.match(r"^добавь к тексту\s*:", text, re.IGNORECASE):
            self.client.send_message(chat_id, self.next_step(session))
            return
        if "pending_text" in session.data and (is_publish_command(text) or is_draft_command(text)):
            self.client.send_message(chat_id, "Сначала решим, что делать с последним сообщением. Напишите «добавь к тексту» или «не добавляй».")
            return

        if session.mode == "confirm_publish":
            if is_publish_command(text):
                self.create_article(user_id, chat_id, Article.Status.PUBLISHED)
            elif is_draft_command(text):
                self.create_article(user_id, chat_id, Article.Status.DRAFT)
            elif confirmation(text) is True or is_yes(text):
                if session.data.get("pending_text"):
                    self.resolve_pending_text(user_id, chat_id, session, add=True)
                    return
                self.client.send_message(chat_id, "Подтвердите точнее: «опубликовать» или «сохранить черновик».")
            elif confirmation(text) is False or is_no(text):
                if session.data.get("pending_text"):
                    self.resolve_pending_text(user_id, chat_id, session, add=False)
                    return
                self.client.send_message(chat_id, "Хорошо, статья остаётся здесь. Можно продолжить правки.")
            elif action == "ready":
                self.show_preview(user_id, chat_id)
            else:
                if direct_fields or re.match(r"^добавь к тексту\s*:", text, re.IGNORECASE):
                    self.update_draft(user_id, chat_id, session, text)
                elif text:
                    self.ask_about_text(user_id, chat_id, session, text)
                else:
                    self.client.send_message(chat_id, self.next_step(session))
            return

        if is_publish_command(text):
            if session.mode != "draft":
                self.client.send_message(chat_id, "Сейчас нет готового черновика. Сначала напишите «новая статья».")
                return
            self.confirm_or_ask_next(user_id, chat_id, want_publish=True)
            return

        if is_draft_command(text):
            if session.mode != "draft":
                self.client.send_message(chat_id, "Сейчас нет готового черновика. Сначала напишите «новая статья».")
                return
            self.confirm_or_ask_next(user_id, chat_id, want_publish=False)
            return

        if action == "ready" or fuzzy_equals(text, {"готово"}, limit=1):
            if session.mode != "draft":
                self.client.send_message(chat_id, "Сейчас нет открытой статьи. Если хотите начать, напишите «новая статья».")
                return
            self.show_preview(user_id, chat_id)
            return

        if session.mode != "draft":
            self.client.send_message(
                chat_id,
                "Я могу помочь со статьёй. Напишите «новая статья», а дальше присылайте заголовок, рубрику, текст и фото обычными сообщениями.",
            )
            return

        if not text:
            self.client.send_message(chat_id, self.next_step(session))
            return
        self.update_draft(user_id, chat_id, session, text)

    def next_step(self, session):
        data = session.data
        mode = session.mode
        if mode in {"confirm_restore", "confirm_unpublish"}:
            return "Жду вашего ответа: «да» или «нет»."
        if mode == "choose_article":
            return "Напишите номер нужной статьи из списка."
        if mode == "choose_translation_language":
            return "На какой язык переводим?"
        if mode == "translation_draft":
            if session.waiting_for == "title":
                return "Пришлите заголовок перевода."
            return "Пришлите текст перевода." if not data.get("body") else "Текст перевода у меня. Можно продолжить или написать «посмотреть статью»."
        if data.get("retry_status"):
            return "Правки остались здесь. Напишите «попробуй ещё раз», чтобы повторить сохранение."
        if data.get("pending_text"):
            return "Последнее сообщение пока отдельно. Напишите «добавь к тексту», если это часть статьи."
        if mode == "edit_article":
            if session.waiting_for in EDIT_FIELDS:
                return EDIT_FIELDS[session.waiting_for][1]
            return f"Открыта статья «{data['title']}». Можно внести правки или написать «посмотреть статью»."
        if mode in {"draft", "confirm_publish"}:
            missing = self.missing_fields(session)
            if missing:
                return {"category": "Подскажите рубрику.", "title": "Пришлите заголовок статьи.", "body": "Пришлите текст статьи."}[missing[0]]
            return "Заголовок и текст уже есть. Можно прислать фото или написать «посмотреть статью»."
        return "Можно начать новую статью или открыть последний черновик. С чего начнём?"

    def ask_about_text(self, user_id, chat_id, session, text):
        if "pending_text" in session.data:
            self.client.send_message(chat_id, "По предыдущему сообщению ещё жду ответа: «добавь к тексту» или «не добавляй». Затем пришлите новое сообщение ещё раз.")
            return
        session.data["pending_text"] = text
        self.set_session(user_id, session)
        self.client.send_message(chat_id, "Это продолжение статьи? Напишите «добавь к тексту» или «не добавляй».")

    def resolve_pending_text(self, user_id, chat_id, session, *, add):
        data = session.data
        pending = data.pop("pending_text")
        if add:
            data["body"] = "\n\n".join(part for part in (data.get("body"), pending) if part)
            data.pop("reviewed", None)
            message = "Добавила к тексту."
        else:
            message = "Хорошо, текст статьи остался прежним."
        self.set_session(user_id, session)
        self.client.send_message(chat_id, message + " " + self.next_step(session))

    def handle_field_request(self, user_id, chat_id, session, request):
        label, _, value = request.partition("\n")
        fields = {
            "заголовок": "title", "название": "title", "подзаголовок": "subtitle",
            "анонс": "excerpt", "описание": "excerpt", "текст": "body",
            "рубрику": "category", "автора": "author",
        }
        field = fields[label]
        if not value:
            session.waiting_for = field
            if session.mode == "confirm_publish":
                session.mode = "draft"
            self.set_session(user_id, session)
            if field == "category":
                self.client.send_message(chat_id, self.category_question())
            else:
                prompt = "Как подписать автора?" if field == "author" else EDIT_FIELDS[field][1]
                self.client.send_message(chat_id, prompt)
            return

        if field == "author":
            self.handle_media_text(user_id, chat_id, session, f"автор: {value}")
            return
        prepared = "рубрика" if field == "category" else EDIT_FIELDS[field][0]
        text = f"{prepared}: {value}"
        if session.mode == "edit_article":
            self.handle_article_edit(user_id, chat_id, session, text)
        else:
            self.update_draft(user_id, chat_id, session, text)

    def update_draft(self, user_id, chat_id, session, text):
        data = session.data
        old_body = data.get("body")
        old_fields = data.copy()
        old_wait = session.waiting_for
        if session.waiting_for == "author" and not extract_labeled_fields(text):
            self.handle_media_text(user_id, chat_id, session, f"автор: {text}")
            return
        continuation = re.fullmatch(r"добавь к тексту\s*:\s*(.+)", text, re.IGNORECASE | re.DOTALL)
        if continuation:
            data["body"] = "\n\n".join(part for part in (old_body, continuation[1].strip()) if part)
            session.waiting_for = "body_more"
        else:
            self.absorb_text(session, text)
        if any(limit and len(data.get(field, "")) > limit for field, (_, _, limit) in EDIT_FIELDS.items()):
            session.data = old_fields
            session.waiting_for = old_wait
            self.client.send_message(chat_id, "Заголовок или подзаголовок слишком длинный. Пришлите более короткий вариант.")
            return
        data.pop("reviewed", None)
        previously_ready = session.mode == "confirm_publish"
        session.mode = "draft"
        self.set_session(user_id, session)
        if previously_ready and not self.missing_fields(session) and data.get("body") == old_body:
            self.client.send_message(chat_id, "Поправила. " + self.next_step(session))
        else:
            self.ask_next(user_id, chat_id)

    def absorb_text(self, session, text):
        fields = extract_labeled_fields(text)

        language = parse_language(fields["language"]) if "language" in fields else ""
        if not language and not session.waiting_for and len(text) < 50:
            language = parse_language(text) if normalize(text) in {"ru", "en", "lt", "русский", "английский", "литовский"} else ""
        if language:
            session.data["language"] = language

        if "title" in fields:
            session.data["title"] = fields["title"]
        if "subtitle" in fields:
            session.data["subtitle"] = fields["subtitle"]
        if "excerpt" in fields:
            session.data["excerpt"] = fields["excerpt"]
        if "body" in fields:
            session.data["body"] = fields["body"]
        if "category" in fields:
            category = self.find_category(fields["category"])
            if category:
                session.data["category_id"] = category.pk

        if fields:
            if "body" in fields:
                session.waiting_for = "body_more"
            elif session.waiting_for == "category" and session.data.get("category_id"):
                session.waiting_for = ""
            elif session.waiting_for in fields:
                session.waiting_for = ""
            return

        if session.waiting_for == "category":
            category = self.find_category(text)
            if category:
                session.data["category_id"] = category.pk
                session.waiting_for = ""
                return

        if session.waiting_for == "body" and text:
            existing = session.data.get("body", "")
            session.data["body"] = f"{existing}\n\n{text.strip()}".strip() if existing else text.strip()
            session.waiting_for = "body_more"
            return

        if session.waiting_for == "body_more" and text:
            existing = session.data.get("body", "")
            session.data["body"] = f"{existing}\n\n{text.strip()}".strip() if existing else text.strip()
            return

        if session.waiting_for in {"title", "subtitle", "excerpt"} and text:
            session.data[session.waiting_for] = text.strip()
            session.waiting_for = ""
            return

        title, body = infer_title_and_body(text)
        if title and "title" not in session.data:
            session.data["title"] = title
        if body and "body" not in session.data:
            session.data["body"] = body

        if len(text) > 500 and "body" not in session.data:
            session.data["body"] = text.strip()

    def handle_photos(self, user_id, chat_id, uploaded):
        session = self.session(user_id)
        if session.mode in {"choose_article", "confirm_unpublish", "confirm_restore", "choose_translation_language"}:
            self.client.send_message(chat_id, "Сначала завершите текущий выбор. После этого можно добавить фотографии.")
            return
        if session.mode == "translation_draft":
            self.client.send_message(chat_id, "Перевод использует фотографии исходной статьи. Пришлите заголовок или текст перевода.")
            return
        if session.mode not in {"draft", "confirm_publish", "edit_article"}:
            session = Session(mode="draft", data={"language": "ru"})
        self.load_edit_media(session)
        photos = current_photos(session.data)
        known_ids = {photo.get("unique_id") or photo.get("file_id") for photo in photos}
        added = 0
        for item in uploaded:
            if len(photos) >= MAX_PHOTOS:
                break
            unique_id = item.get("file_unique_id") or item["file_id"]
            if unique_id in known_ids or item["file_id"] in known_ids:
                continue
            photos.append({"file_id": item["file_id"], "unique_id": unique_id})
            known_ids.add(unique_id)
            added += 1
        if added:
            session.data["photos_changed"] = True
            session.data.pop("reviewed", None)
        self.set_session(user_id, session)
        message = f"Приняла фото: {added}. Всего в статье: {len(photos)}."
        if len(photos) == MAX_PHOTOS:
            message += f" Лимит: {MAX_PHOTOS} фото."
        self.client.send_message(chat_id, message)
        if session.mode == "draft" and self.missing_fields(session):
            self.ask_next(user_id, chat_id)

    def load_edit_media(self, session):
        if session.mode != "edit_article" or "photos" in session.data:
            return
        item = ArticleTranslation.objects.select_related("article__author").filter(pk=session.data["translation_id"]).first()
        if item:
            session.data["photos"], session.data["cover_index"] = saved_photos(item.article)
            session.data["author_display"] = item.article.author.name if item.article.author else "Редакция"

    def handle_media_text(self, user_id, chat_id, session, text):
        match = re.fullmatch(r"(?:автор|author)\s*:\s*(.+)", text, re.IGNORECASE)
        author = match[1] if match else ""
        if not author and session.waiting_for == "author" and text and not interpret(text) and not extract_labeled_fields(text):
            author = text
        if author:
            name = " ".join(author.split())
            if len(name) > 200:
                self.client.send_message(chat_id, "Имя автора должно быть не длиннее 200 символов.")
                return True
            session.data["author_name"] = name
            if session.waiting_for == "author":
                session.waiting_for = ""
            session.data.pop("reviewed", None)
            self.set_session(user_id, session)
            self.client.send_message(chat_id, f"Подпишу статью: {name}.")
            return True

        lowered = normalize(text)
        show_photo = re.fullmatch(r"покажи фото ([0-9]{1,2})", lowered)
        if show_photo or lowered in {"покажи фото", "фотографии", "фото"}:
            self.load_edit_media(session)
            photos = current_photos(session.data)
            index = int(show_photo[1]) - 1 if show_photo else session.data.get("cover_index", 0)
            if photos and 0 <= index < len(photos):
                self.send_overview(chat_id, session, f"Фото №{index + 1}. {self.photo_summary(session.data)}", index=index)
            else:
                self.client.send_message(chat_id, "Такого номера нет." if photos else "В статье пока нет фотографий.")
            return True
        cover = re.fullmatch(r"(?:поставь\s+)?(?:(\w+)\s+фото\s+на\s+обложку|обложка\s+(\w+))", lowered)
        remove = re.fullmatch(r"(?:убери|удали)\s+(?:(\w+)\s+фото|фото\s+(\w+))", lowered)
        match = cover or remove
        if not match:
            return False

        self.load_edit_media(session)
        raw = match[1] or match[2]
        numbers = {"первое": 1, "второе": 2, "третье": 3, "четвертое": 4, "пятое": 5,
                   "шестое": 6, "седьмое": 7, "восьмое": 8, "девятое": 9, "десятое": 10}
        number = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 2 else numbers.get(raw, 0)
        photos = current_photos(session.data)
        if not 1 <= number <= len(photos):
            self.client.send_message(chat_id, "Такого номера нет. Напишите «покажи фото» или укажите номер цифрой.")
            return True

        index = number - 1
        selected = session.data.get("cover_index", 0)
        if cover:
            selected = index
        else:
            photos.pop(index)
            if selected == index:
                selected = 0
            elif selected > index:
                selected -= 1
        session.data.update(cover_index=selected, photos_changed=True)
        session.data.pop("reviewed", None)
        self.set_session(user_id, session)
        self.send_overview(chat_id, session, self.photo_summary(session.data))
        return True

    def photo_summary(self, data):
        count = len(current_photos(data))
        selected = data.get("cover_index", 0) + 1
        return f"Фото: {count}. Обложка: фото №{selected}." if count else "Фото: нет."

    def send_overview(self, chat_id, session, summary, *, index=None):
        data = session.data
        photos = current_photos(data)
        if photos:
            photo = photos[data.get("cover_index", 0) if index is None else index]
            reference = photo.get("file_id") or "https://sanghaya.art/media/" + quote(photo["path"])
            fits_caption = len(summary.encode("utf-16-le")) // 2 <= 1024
            try:
                self.client.send_photo(chat_id, reference, summary if fits_caption else "")
            except (urllib.error.URLError, TimeoutError, RuntimeError):
                logger.warning("Could not send photo preview")
            else:
                if fits_caption:
                    return
        self.client.send_message(chat_id, summary)

    def send_site_preview(self, user_id, chat_id, session):
        data = session.data
        if not data.get("title") or not data.get("body"):
            self.client.send_message(chat_id, "Когда будут заголовок и текст, я смогу показать статью.")
            return
        self.load_edit_media(session)
        photos = current_photos(data)[:]
        if photos:
            photos.insert(0, photos.pop(data.get("cover_index", 0)))
        preview_data = {
            **data,
            "preview_images": [
                {key: photo[key] for key in ("path", "caption", "file_id") if key in photo}
                for photo in photos
            ],
        }
        language = data.get("language")
        if not language and data.get("translation_id"):
            language = ArticleTranslation.objects.filter(pk=data["translation_id"]).values_list("language", flat=True).first()
        if language not in LANGUAGE_LABELS:
            language = "ru"
        if any("file_id" in photo for photo in preview_data["preview_images"]):
            self.client.send_message(chat_id, "Готовлю ссылку с фотографиями.")
            if getattr(self, "uploads", None):
                future = self.uploads.submit(self.build_preview, preview_data, language)
                self.pending_previews[user_id] = (future, chat_id)
                return
        self.reply_with_preview(chat_id, lambda: create_preview(preview_data, language, self.client))

    def build_preview(self, data, language):
        close_old_connections()
        try:
            return create_preview(data, language, self.client)
        finally:
            close_old_connections()

    def reply_with_preview(self, chat_id, build):
        try:
            link = build()
        except PhotoDownloadError as exc:
            self.client.send_message(chat_id, f"Фото №{exc.index} не загрузилось. Текст и фотографии остались в диалоге. Напишите «посмотреть статью», чтобы повторить.")
        except Exception as exc:
            logger.error("Preview failed: %s", type(exc).__name__)
            self.client.send_message(chat_id, "Не удалось подготовить ссылку. Попробуйте написать «посмотреть статью» ещё раз.")
        else:
            self.client.send_message(chat_id, f"Вот как выглядит статья. Ссылка действует 24 часа:\n{link}")

    def finish_previews(self):
        for user_id, (future, chat_id) in list(self.pending_previews.items()):
            if future.done():
                del self.pending_previews[user_id]
                try:
                    self.reply_with_preview(chat_id, future.result)
                except (urllib.error.URLError, TimeoutError, RuntimeError):
                    logger.warning("Could not send Telegram preview link")

    def start_translation(self, user_id, chat_id, session, language):
        item = ArticleTranslation.objects.select_related("article__author").filter(pk=session.data["translation_id"]).first()
        if not item:
            self.reset_session(user_id)
            self.client.send_message(chat_id, "Исходная статья больше недоступна.")
            return
        current = item.article.translations.filter(language=language).first()
        if current:
            self.start_article_edit(user_id, chat_id, current)
            self.client.send_message(chat_id, "У этой статьи уже есть версия на этом языке. Я открыла её для правок.")
            return
        photos, cover = saved_photos(item.article)
        draft = Session(mode="translation_draft", waiting_for="title", data={
            "article_id": item.article_id, "source_title": item.title,
            "category_id": item.article.category_id,
            "language": language, "photos": photos, "cover_index": cover,
            "author_display": item.article.author.name if item.article.author else "Редакция",
        })
        self.set_session(user_id, draft)
        self.client.send_message(chat_id, f"Добавляю перевод к статье «{item.title}». Пришлите заголовок перевода.")

    def handle_translation(self, user_id, chat_id, session, text, action=""):
        data = session.data
        command = normalize(text)
        if command in {"покажи текст", "покажи весь текст"}:
            self.client.send_message(chat_id, data.get("body") or "Текст пока не добавлен.")
            return
        if action in {"preview", "review", "ready"}:
            self.send_site_preview(user_id, chat_id, session)
            if data.get("body"):
                self.client.send_message(chat_id, "Напишите «опубликуй» или «сохрани черновик».")
            return
        publish = action == "publish"
        save_draft = action == "save_draft" or command == "сохрани перевод"
        if publish or save_draft:
            if not data.get("title") or not data.get("body"):
                self.client.send_message(chat_id, "Сначала пришлите заголовок и текст перевода.")
                return
            self.save_translation(user_id, chat_id, session, publish)
            return
        if action == "pause":
            self.client.send_message(chat_id, "Хорошо, пока не публикую. Текст перевода остался здесь.")
            return
        if action == "question":
            self.client.send_message(chat_id, self.next_step(session))
            return
        if not text:
            return
        if session.waiting_for == "title":
            title = extract_labeled_fields(text).get("title", text).strip()
            if len(title) > 250:
                self.client.send_message(chat_id, "Заголовок слишком длинный. Пришлите более короткий.")
                return
            data["title"] = title
            session.waiting_for = "body"
            self.set_session(user_id, session)
            self.client.send_message(chat_id, "Теперь пришлите текст перевода. Можно несколькими сообщениями.")
        else:
            data["body"] = "\n\n".join(part for part in (data.get("body"), text) if part)
            self.set_session(user_id, session)
            self.client.send_message(chat_id, "Текст приняла. Можно продолжить или написать «посмотреть статью».")

    def save_translation(self, user_id, chat_id, session, publish):
        data = session.data
        with transaction.atomic():
            article = Article.objects.filter(pk=data["article_id"]).first()
            item = None
            if article and not article.translations.filter(language=data["language"]).exists():
                desired_status = Article.Status.PUBLISHED if publish else article.status
                updated_at = timezone.now()
                updated = Article.objects.filter(pk=article.pk, updated_at=article.updated_at).update(
                    status=desired_status, updated_at=updated_at,
                    published_at=article.published_at or (updated_at if publish else None),
                )
                if updated:
                    if not publish:
                        article.updated_at = updated_at
                    item = ArticleTranslation.objects.create(
                        article=article, language=data["language"],
                        title=data["title"], body=data["body"], seo_title=data["title"],
                        slug=make_slug(data["title"], data["language"]), is_draft=True,
                    )
                    if publish:
                        remember_revision(article, item, updated_at)
                        item.is_draft = False
                        item.save(update_fields=["is_draft"])
        if item is None:
            self.client.send_message(chat_id, "Статья изменилась или перевод уже появился. Текст остался здесь. Напишите «покажи текст», чтобы забрать его.")
            return
        if publish:
            self.set_session(user_id, Session(data={"last_translation_id": item.pk}))
            self.client.send_message(chat_id, f"Перевод опубликован.\n{article_url(item)}")
        else:
            self.start_article_edit(user_id, chat_id, item)
            self.client.send_message(chat_id, "Перевод сохранён как черновик. Когда будете готовы, напишите «опубликуй».")

    def request_restore(self, user_id, chat_id, session):
        data = session.data
        item = ArticleTranslation.objects.select_related("article").filter(pk=data["translation_id"]).first()
        revision = EditorialRevision.objects.filter(article=item.article).first() if item else None
        if not revision:
            self.client.send_message(chat_id, "У статьи пока нет сохранённой предыдущей версии.")
            return
        if revision.article_updated_at != item.article.updated_at:
            self.client.send_message(chat_id, "Статью уже изменили после этой правки. Остановилась, чтобы не затереть новые изменения.")
            return
        data.update(restore_stamp=revision.saved_at.isoformat(), restore_update=revision.article_updated_at.isoformat())
        session.mode = "confirm_restore"
        self.set_session(user_id, session)
        self.client.send_message(chat_id, f"Вернуть предыдущую версию «{revision.content['text']['title']}»? Напишите «да» или «нет».")

    def finish_restore(self, user_id, chat_id, session, command):
        data = session.data
        session.mode = "edit_article"
        stamp = data.pop("restore_stamp")
        updated = data.pop("restore_update")
        self.set_session(user_id, session)
        if command not in {"да", "верни", "подтверждаю"}:
            self.client.send_message(chat_id, "Оставила статью как есть.")
            return
        article_id = ArticleTranslation.objects.filter(pk=data["translation_id"]).values_list("article_id", flat=True).first()
        item = restore_revision(article_id, stamp, updated) if article_id else None
        if item:
            self.set_session(user_id, Session(data={"last_translation_id": item.pk}))
            link = f"\n{article_url(item)}" if item.article.status == Article.Status.PUBLISHED and not item.is_draft else ""
            self.client.send_message(chat_id, f"Предыдущая версия восстановлена.{link}")
        else:
            self.client.send_message(chat_id, "Не удалось восстановить версию. Статья или её фотографии изменились.")

    def list_drafts(self, chat_id):
        drafts = (
            ArticleTranslation.objects.filter(Q(article__status=Article.Status.DRAFT) | Q(is_draft=True))
            .order_by("-article__updated_at", "language")[:10]
        )
        lines = [f"#{item.article_id} — {item.title} [{item.language.upper()}]" for item in drafts]
        self.client.send_message(
            chat_id,
            "Черновики\n" + "\n".join(lines) + "\n\nМожно написать «открой последний черновик» или назвать статью."
            if lines else "Сохранённых черновиков пока нет. Можно начать новую статью.",
        )

    def open_article(self, user_id, chat_id, reference):
        kind, _, remainder = reference.partition(" ")
        records = ArticleTranslation.objects.select_related("article").order_by("-article_id", "language")
        if normalize(reference) in {"последний черновик", "последний мой черновик", "самый свежий черновик", "последнюю статью", "последнюю публикацию"}:
            if "черновик" in normalize(reference):
                records = records.filter(Q(article__status=Article.Status.DRAFT) | Q(is_draft=True))
                item = records.order_by("-article__updated_at", "language").first()
            else:
                item = records.filter(article__status=Article.Status.PUBLISHED, is_draft=False).order_by("-article__published_at", "language").first()
            if item:
                self.start_article_edit(user_id, chat_id, item)
            else:
                self.client.send_message(chat_id, "Пока не нашла такой статьи. Можно начать новую.")
            return
        if normalize(kind) in {"черновик", "статью", "статья", "публикацию"}:
            if normalize(kind) == "черновик":
                records = records.filter(Q(article__status=Article.Status.DRAFT) | Q(is_draft=True))
            reference = remainder.strip()
        reference = re.sub(r"^про\s+", "", reference, flags=re.IGNORECASE).strip(' «»"')
        parsed_url = urlsplit(reference) if reference.startswith(("https://", "http://")) else None
        if parsed_url:
            match = re.fullmatch(r"/(ru|en|lt)/articles/([\w-]+)/?", unquote(parsed_url.path))
            if parsed_url.hostname not in {"sanghaya.art", "www.sanghaya.art"} or not match:
                self.client.send_message(chat_id, "Пришлите ссылку на статью Sanghaya или её заголовок.")
                return
            matches = list(records.filter(language=match[1], slug=match[2]))
        elif reference.lstrip("#").isascii() and reference.lstrip("#").isdigit() and len(reference) <= 11:
            matches = list(records.filter(article_id=int(reference.lstrip("#"))))
        elif reference and normalize(reference):
            query = normalize(reference)
            matches = []
            exact = []
            for item in records:
                title = normalize(item.title)
                if title == query:
                    exact.append(item)
                elif all(word in title for word in query.split()):
                    matches.append(item)
            matches = exact or matches
        else:
            matches = []

        if not matches:
            self.client.send_message(chat_id, "Статью не нашла. Напишите часть заголовка, номер из списка или ссылку.")
        elif len(matches) == 1:
            self.start_article_edit(user_id, chat_id, matches[0])
        elif len(matches) <= 8:
            self.set_session(user_id, Session(mode="choose_article", data={"choices": [item.pk for item in matches]}))
            lines = [f"{index}. {item.title} [{item.language.upper()}] (#{item.article_id})" for index, item in enumerate(matches, 1)]
            self.client.send_message(chat_id, "Какую версию открыть? Напишите номер строки.\n" + "\n".join(lines))
        else:
            self.client.send_message(chat_id, "Нашлось много статей. Напишите больше слов из заголовка или пришлите ссылку.")

    def start_article_edit(self, user_id, chat_id, item, *, announce=True):
        article = item.article
        data = {name: getattr(item, name) for name in EDIT_FIELDS}
        data.update(
            translation_id=item.pk, category_id=article.category_id,
            updated_at=article.updated_at.isoformat(), status=article.status,
            translation_draft=item.is_draft, language=item.language,
        )
        session = Session(mode="edit_article", data=data)
        self.load_edit_media(session)
        self.set_session(user_id, session)
        if announce:
            self.send_overview(chat_id, session, self.edit_summary(session, item.language))

    def edit_summary(self, session, language):
        data = session.data
        published = data["status"] == Article.Status.PUBLISHED and not data.get("translation_draft")
        status = "опубликована" if published else "черновик"
        category = Category.objects.filter(pk=data["category_id"]).first()
        excerpt = data["body"][:180].strip()
        if len(data["body"]) > 180:
            excerpt += "…"
        action = "«сохрани правки»" if published else "«сохрани черновик» или «опубликуй»"
        return (
            f"{data['title']} [{language.upper()}] · {status}\n"
            f"Автор: {data.get('author_name') or data.get('author_display', 'Редакция')}\n"
            f"Рубрика: {category_title(category) if category else 'не указана'}\n"
            f"{self.photo_summary(data)}\n"
            f"Анонс: {(data['excerpt'] or 'нет')[:130]}\n\n{excerpt}\n\n"
            "Напишите «исправь заголовок», «исправь текст» или «рубрика: …». "
            f"Чтобы применить изменения: {action}. Для просмотра на сайте напишите «посмотреть статью»."
        )

    def handle_article_edit(self, user_id, chat_id, session, text, action=""):
        lowered = normalize(text)
        if session.mode == "choose_article":
            if not lowered.isascii() or not lowered.isdigit() or len(lowered) > 2:
                self.client.send_message(chat_id, "Напишите номер строки или «отмена».")
                return
            choices = session.data["choices"]
            index = int(lowered) - 1
            if not 0 <= index < len(choices):
                self.client.send_message(chat_id, "Такого номера в списке нет.")
                return
            item = ArticleTranslation.objects.select_related("article").filter(pk=choices[index]).first()
            if item:
                self.start_article_edit(user_id, chat_id, item)
            else:
                self.reset_session(user_id)
                self.client.send_message(chat_id, "Эта версия больше недоступна.")
            return

        data = session.data
        if session.mode == "confirm_unpublish":
            answer = confirmation(text)
            if answer is True:
                self.save_article_edit(user_id, chat_id, session, Article.Status.DRAFT, status_only=True)
            elif answer is False:
                session.mode = "edit_article"
                self.set_session(user_id, session)
                self.client.send_message(chat_id, "Публикация остаётся на сайте. Можно продолжить правки.")
            else:
                self.client.send_message(chat_id, "Снять статью с сайта? Ответьте «да» или «нет».")
            return

        if action == "unpublish":
            if data["status"] == Article.Status.DRAFT or data.get("translation_draft"):
                self.client.send_message(chat_id, "Эта статья уже черновик.")
            else:
                session.mode = "confirm_unpublish"
                self.set_session(user_id, session)
                self.client.send_message(
                    chat_id, f"Снять «{data['title']}» с сайта на всех языках? Напишите «да» или «нет».",
                )
            return

        if action == "text":
            self.client.send_message(chat_id, data["body"])
            return
        if action in {"review", "ready"}:
            language = ArticleTranslation.objects.filter(pk=data["translation_id"]).values_list("language", flat=True).first()
            if language:
                data["reviewed"] = True
                self.set_session(user_id, session)
                self.send_overview(chat_id, session, self.edit_summary(session, language))
            else:
                self.reset_session(user_id)
                self.client.send_message(chat_id, "Эта версия больше недоступна.")
            return

        if not session.waiting_for:
            if action == "save":
                self.save_article_edit(user_id, chat_id, session, Article.Status.DRAFT if data.get("translation_draft") else data["status"])
                return
            if is_publish_command(text):
                self.save_article_edit(user_id, chat_id, session, Article.Status.PUBLISHED)
                return
            if is_draft_command(text):
                if data["status"] == Article.Status.PUBLISHED and not data.get("translation_draft"):
                    self.client.send_message(chat_id, "Статья уже опубликована. Напишите «сохрани правки» или «сними с публикации».")
                else:
                    self.save_article_edit(user_id, chat_id, session, Article.Status.DRAFT)
                return

        if action in {"question", "open", "new", "continue", "save", "save_draft", "publish"}:
            self.client.send_message(chat_id, self.next_step(session))
            return

        for field, (label, prompt, _) in EDIT_FIELDS.items():
            if lowered in {f"исправь {label}", f"измени {label}", f"замени {label}"}:
                session.waiting_for = field
                self.set_session(user_id, session)
                self.client.send_message(chat_id, prompt)
                return

        continuation = re.fullmatch(r"добавь к тексту\s*:\s*(.+)", text, re.IGNORECASE | re.DOTALL)
        fields = extract_labeled_fields(text)
        if continuation:
            fields = {"body": f"{data['body']}\n\n{continuation[1].strip()}"}
        elif not fields and session.waiting_for and text:
            fields = {session.waiting_for: text}
        changes = {field: value for field, value in fields.items() if field in EDIT_FIELDS}

        if "category" in fields:
            category = self.find_category(fields["category"])
            if not category:
                self.client.send_message(chat_id, self.category_question())
                return
            changes["category_id"] = category.pk

        for field, value in changes.items():
            if field in EDIT_FIELDS:
                label, _, limit = EDIT_FIELDS[field]
                if limit and len(value) > limit:
                    self.client.send_message(chat_id, f"Поле «{label}» должно быть не длиннее {limit} символов.")
                    return

        if changes:
            data.pop("reviewed", None)
            data.update(changes)
            session.waiting_for = ""
            self.set_session(user_id, session)
            self.client.send_message(chat_id, "Правка подготовлена. Напишите «покажи, как выглядит» или «сохрани правки».")
        else:
            self.client.send_message(chat_id, "Напишите, что изменить: «исправь заголовок», «исправь текст» или «рубрика: …».")

    def save_article_edit(self, user_id, chat_id, session, status, *, status_only=False):
        data = session.data
        if not status_only and (not data["title"].strip() or not data["body"].strip()):
            self.client.send_message(chat_id, "Перед сохранением нужны заголовок и текст.")
            return
        self.load_edit_media(session)
        if not status_only and not data.get("reviewed") and (data.get("photos_changed") or "author_name" in data):
            item = ArticleTranslation.objects.filter(pk=data["translation_id"]).first()
            if item:
                data["reviewed"] = True
                self.set_session(user_id, session)
                self.send_overview(chat_id, session, self.edit_summary(session, item.language))
                return
        self.start_write(user_id, chat_id, session, status, status_only=status_only)

    def start_write(self, user_id, chat_id, session, status, *, status_only=False):
        data = session.data
        editing = session.mode in {"edit_article", "confirm_unpublish"}
        photos = current_photos(data) if not status_only and (not editing or data.get("photos_changed")) else None
        if not status_only:
            data["retry_status"] = status
        if not editing:
            data.setdefault("submission_id", uuid4().hex)
        self.set_session(user_id, session)
        if photos and any("file_id" in photo for photo in photos):
            try:
                self.client.send_message(chat_id, "Начинаю загружать фотографии. Сообщу, когда статья сохранится.")
            except (urllib.error.URLError, TimeoutError, RuntimeError):
                logger.warning("Could not send upload acknowledgement")
            if getattr(self, "uploads", None):
                future = self.uploads.submit(self.write_in_worker, data, status, photos, editing)
                self.pending_writes[user_id] = (future, chat_id, session, status)
                return
        self.complete_write(user_id, chat_id, session, status, status_only, lambda: self.persist_article(data, status, photos, editing, status_only))

    def write_in_worker(self, data, status, photos, editing):
        close_old_connections()
        try:
            return self.persist_article(data, status, photos, editing, False)
        finally:
            close_old_connections()

    def finish_uploads(self):
        for user_id, (future, chat_id, session, status) in list(self.pending_writes.items()):
            if future.done():
                del self.pending_writes[user_id]
                try:
                    self.complete_write(user_id, chat_id, session, status, False, future.result)
                except (urllib.error.URLError, TimeoutError, RuntimeError):
                    logger.warning("Could not send upload result")

    def persist_article(self, data, status, photos, editing, status_only):
        if not editing:
            previous = PublicationReceipt.objects.select_related("translation__article").filter(pk=data["submission_id"]).first()
            if previous:
                return previous.translation, previous.translation.article.updated_at
        with prepare_photos(self.client, photos or []) as prepared, track_photo_writes() as saved_files, transaction.atomic():
            if not editing:
                item, updated_at = self.persist_new_article(data, status, photos, prepared, saved_files)
                PublicationReceipt.objects.create(pk=data["submission_id"], translation=item)
                return item, updated_at

            item = ArticleTranslation.objects.select_related("article").filter(pk=data["translation_id"]).first()
            if item is None:
                return None
            article = item.article
            article_status = article.status if item.is_draft and status == Article.Status.DRAFT and not status_only else status
            fields = {"status": article_status, "updated_at": timezone.now()}
            if status == Article.Status.PUBLISHED and article.published_at is None:
                fields["published_at"] = fields["updated_at"]
            if not status_only:
                fields["category_id"] = data["category_id"]
            if not Article.objects.filter(pk=article.pk, updated_at=data["updated_at"]).update(**fields):
                return None
            remember_revision(article, item, fields["updated_at"])
            if not status_only:
                if "author_name" in data:
                    Article.objects.filter(pk=article.pk).update(author=resolve_author(data))
                if photos is not None:
                    save_gallery(article, photos, data.get("cover_index", 0), item.slug, prepared, saved_files)
                for field in EDIT_FIELDS:
                    setattr(item, field, data[field])
                item.seo_title = item.title
                item.seo_description = item.excerpt
                if status == Article.Status.PUBLISHED:
                    item.is_draft = False
                item.save(update_fields=[*EDIT_FIELDS, "seo_title", "seo_description", "is_draft"])
            return item, fields["updated_at"]

    def complete_write(self, user_id, chat_id, session, status, status_only, write):
        data = session.data
        try:
            result = write()
        except PhotoDownloadError as exc:
            self.client.send_message(chat_id, f"Не удалось загрузить фото №{exc.index}. Текст и выбор фото сохранены. Напишите «повтори загрузку» или уберите это фото и сохраните статью.")
            return
        except Exception as exc:
            logger.error("Article save failed: %s", type(exc).__name__)
            if status_only:
                session.mode = "edit_article"
                self.set_session(user_id, session)
                self.client.send_message(chat_id, "Не удалось снять статью с публикации. Напишите «сними с публикации», чтобы повторить.")
            else:
                self.client.send_message(chat_id, "Не удалось сохранить статью. Правки остались в диалоге. Напишите «повтори сохранение».")
            return
        if result is None:
            data.pop("retry_status", None)
            session.mode = "edit_article"
            self.set_session(user_id, session)
            self.client.send_message(chat_id, "Статья изменилась, пока вы её редактировали. Можно забрать свой текст командой «покажи текст», затем написать «отмена» и снова открыть статью.")
            return

        item, updated_at = result
        data.pop("retry_status", None)
        if status_only:
            data["status"] = status
            data["updated_at"] = updated_at.isoformat()
            session.mode = "edit_article"
            self.set_session(user_id, session)
            self.client.send_message(chat_id, f"«{item.title}» снята с сайта. Её можно снова опубликовать из черновиков.")
            return

        final_status = status if "translation_id" in data else item.article.status
        if final_status == Article.Status.PUBLISHED:
            message = f"Правки сохранены.\n{article_url(item)}" if data.get("status") == status and not data.get("translation_draft") else f"«{item.title}» опубликована.\n{article_url(item)}"
        else:
            message = f"Черновик «{item.title}» сохранён. Чтобы продолжить, напишите «открой {item.article_id}»."
        self.set_session(user_id, Session(data={"last_translation_id": item.pk}))
        self.client.send_message(chat_id, message)

    def ask_next(self, user_id, chat_id):
        session = self.session(user_id)
        missing = self.missing_fields(session)

        if not missing:
            if session.waiting_for == "body_more":
                self.set_session(user_id, session)
                self.client.send_message(
                    chat_id,
                    "Текст приняла. Можно прислать ещё продолжение. Когда статья закончена, напишите «готово».",
                )
            else:
                self.show_preview(user_id, chat_id)
            return

        field_name = missing[0]
        session.waiting_for = field_name
        self.set_session(user_id, session)

        if field_name == "category":
            self.client.send_message(chat_id, self.category_question())
        elif field_name == "title":
            self.client.send_message(chat_id, "Какой заголовок у статьи?")
        elif field_name == "body":
            self.client.send_message(
                chat_id,
                "Пришлите текст статьи. Можно одним большим сообщением или несколькими частями. Когда закончите, напишите «готово».",
            )
        elif field_name == "excerpt":
            self.client.send_message(chat_id, "Пришлите короткий анонс. Если не нужен, напишите «без анонса».")

    def show_preview(self, user_id, chat_id):
        session = self.session(user_id)
        missing = self.missing_fields(session)
        if missing:
            self.ask_next(user_id, chat_id)
            return
        session.mode = "confirm_publish"
        session.waiting_for = ""
        session.data["reviewed"] = True
        self.set_session(user_id, session)
        self.send_overview(chat_id, session, self.preview_text(session))

    def confirm_or_ask_next(self, user_id, chat_id, want_publish):
        session = self.session(user_id)
        missing = self.missing_fields(session)
        if missing:
            self.ask_next(user_id, chat_id)
            return
        status = Article.Status.PUBLISHED if want_publish else Article.Status.DRAFT
        self.create_article(user_id, chat_id, status)

    def missing_fields(self, session):
        missing = []
        for field_name in ["category", "title", "body"]:
            key = "category_id" if field_name == "category" else field_name
            if not session.data.get(key):
                missing.append(field_name)
        return missing

    def preview_text(self, session):
        data = session.data
        category = Category.objects.get(pk=data["category_id"])
        excerpt = (data.get("excerpt") or "нет")[:130]
        return (
            "Черновик готов.\n\n"
            f"Язык: {LANGUAGE_LABELS.get(data.get('language', 'ru'))}\n"
            f"Рубрика: {category_title(category)}\n"
            f"Заголовок: {data['title']}\n"
            f"Автор: {data.get('author_name') or 'Редакция'}\n"
            f"Анонс: {excerpt}\n"
            f"{self.photo_summary(data)}\n"
            f"Текст: {len(data['body'])} символов\n\n"
            "Напишите «посмотреть статью», «опубликуй» или «сохрани черновик»."
        )

    def category_question(self):
        lines = ["В какую рубрику поставить статью? Можно написать название или номер:"]
        for index, category in enumerate(get_categories(), start=1):
            lines.append(f"{index}. {category_title(category)}")
        return "\n".join(lines)

    def find_category(self, value):
        value = normalize(value)
        if not value:
            return None
        categories = list(get_categories())

        if value.isascii() and value.isdigit() and len(value) <= 3:
            index = int(value) - 1
            if 0 <= index < len(categories):
                return categories[index]

        value = re.sub(r"^(?:(?:давайте|пожалуйста|поставь|добавь|в|рубрику|рубрика)\s+)+", "", value)
        titles = [
            (category, normalize(translation.title))
            for category in categories for translation in category.translations.all() if translation.title
        ]
        for category, title in titles:
            if title == value:
                return category

        if len(value) >= 4:
            starts = {category.pk: category for category, title in titles if any(word.startswith(value) for word in title.split())}
            if len(starts) == 1:
                return next(iter(starts.values()))
            fuzzy = {category.pk: category for category, title in titles if edit_distance(value, title, limit=2) <= 2}
            if len(fuzzy) == 1:
                return next(iter(fuzzy.values()))
        return None

    def create_article(self, user_id, chat_id, status):
        session = self.session(user_id)
        if self.missing_fields(session):
            self.ask_next(user_id, chat_id)
            return
        if not session.data.get("reviewed") and (current_photos(session.data) or session.data.get("author_name")):
            self.show_preview(user_id, chat_id)
            return
        self.start_write(user_id, chat_id, session, status)

    def persist_new_article(self, data, status, photos, prepared, saved_files):
        category = Category.objects.get(pk=data["category_id"])
        language = data.get("language", "ru")
        excerpt = data.get("excerpt", "")
        if normalize(excerpt) in {"без анонса", "не нужен", "нет"}:
            excerpt = ""

        article = Article.objects.create(
            category=category,
            author=resolve_author(data),
            status=status,
            published_at=timezone.now() if status == Article.Status.PUBLISHED else None,
        )
        translation = ArticleTranslation.objects.create(
            article=article,
            language=language,
            title=data["title"],
            slug=make_slug(data["title"], language),
            subtitle=data.get("subtitle", ""),
            excerpt=excerpt,
            body=data["body"],
            seo_title=data["title"],
            seo_description=excerpt,
        )

        if photos:
            save_gallery(article, photos, data.get("cover_index", 0), translation.slug, prepared, saved_files)
        return translation, article.updated_at

    def list_articles(self, chat_id, queryset, title):
        articles = queryset.prefetch_related("translations").order_by("-published_at", "-created_at")[:10]
        lines = [title]
        for article in articles:
            status = "опубликована" if article.status == Article.Status.PUBLISHED else "черновик"
            lines.append(f"#{article.pk} — {article_title(article)} ({status})")
        if len(lines) == 1:
            lines.append("Пока пусто.")
        self.client.send_message(chat_id, "\n".join(lines))


class Command(BaseCommand):
    help = "Runs the private Telegram editorial bot."

    def handle(self, *args, **options):
        token = getattr(settings, "TELEGRAM_EDITOR_BOT_TOKEN", "")
        allowed_user_ids = getattr(settings, "TELEGRAM_EDITOR_ALLOWED_USER_IDS", [])

        if not token:
            raise CommandError("TELEGRAM_EDITOR_BOT_TOKEN is not configured.")

        if not allowed_user_ids:
            raise CommandError("TELEGRAM_EDITOR_ALLOWED_USER_IDS is empty.")

        logging.basicConfig(level=logging.INFO)
        self.stdout.write(self.style.SUCCESS("Starting Sanghaya editorial bot."))
        EditorBot(TelegramClient(token), allowed_user_ids).run()
