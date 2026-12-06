import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Intent:
    action: str
    value: str = ""


def normalize(value):
    words = re.sub(r"[^\w\s]", " ", value.casefold().replace("ё", "е"))
    return " ".join(words.split())


PHRASES = {
    "hello": {"привет", "здравствуйте", "добрый день", "доброе утро", "добрый вечер"},
    "thanks": {"спасибо", "большое спасибо", "спасибо большое", "благодарю"},
    "status": {"что дальше", "на чем мы остановились", "что уже есть", "чего не хватает", "что осталось", "где мы остановились", "как идет работа"},
    "drafts": {"черновики", "мои черновики", "список черновиков", "drafts"},
    "latest": {"последние", "последние статьи", "последние публикации", "latest"},
    "new": {"новая статья", "новую статью", "хочу статью", "хочу новую статью", "создать статью", "давай новую статью"},
    "preview": {"посмотреть статью", "покажи статью", "предпросмотр на сайте", "как выглядит статья", "как выглядит статья на сайте", "как это выглядит на сайте"},
    "photos": {"фото дошли", "фотографии дошли", "фото пришли", "сколько фото", "сколько фотографий", "фото загрузились"},
    "restore": {"вернуть как было", "верни как было", "отмени последнюю правку", "верни предыдущую версию"},
    "retry": {"повтори загрузку", "повтори сохранение", "попробуй снова", "попробуй еще раз"},
    "continue": {"продолжим", "продолжим работу", "хочу продолжить", "продолжить работу"},
    "ready": {"готово", "все", "это все", "закончила", "закончил", "текст готов", "это весь текст", "проверь", "посмотри"},
    "review": {"предпросмотр", "покажи как выглядит"},
    "publish": {"опубликовать", "опубликуй", "публикуй", "публикуем", "в публикацию"},
    "save_draft": {"черновик", "сохранить черновик", "сохрани черновик", "в черновик", "пока черновик"},
    "save": {"сохрани", "сохрани правки", "сохранить правки"},
    "unpublish": {"сними с публикации", "снять с публикации", "убери с сайта"},
    "pause": {"не публикуй", "пока не публикуй", "не публикуй пока", "пока не надо публиковать", "давай пока не будем публиковать"},
    "add_text": {"это продолжение", "добавь к тексту", "добавь в текст", "это часть статьи"},
    "keep_text": {"это не текст статьи", "не добавляй", "это был вопрос", "не добавляй в статью"},
}
PHRASE_ACTION = {phrase: action for action, phrases in PHRASES.items() for phrase in phrases}
PUBLICATION_ACTIONS = {"publish", "save", "save_draft", "unpublish", "restore"}

POLITE_START = re.compile(
    r"^(?:(?:здравствуйте|привет|добрый день|доброе утро|добрый вечер|пожалуйста|а|ну)[,! ]+)+",
    re.IGNORECASE,
)
POLITE_END = re.compile(r"[, ]+пожалуйста[.!? ]*$", re.IGNORECASE)
OPEN = re.compile(
    r"^(?:открой(?:те)?|открыть|продолжи(?:те)?|продолжить|редактируй(?:те)?|редактировать)\s+(.+)$",
    re.IGNORECASE,
)
FIELD_REQUEST = re.compile(
    r"^(?:(?:исправь(?:те)?|исправить|измени(?:те)?|изменить|замени(?:те)?|заменить|поменяй(?:те)?|поменять)"
    r"\s+(?:мне\s+)?)(заголовок|название|подзаголовок|анонс|описание|текст|рубрику|автора)"
    r"(?:\s*(?::|\s+на\s)\s*(.+))?[.! ]*$", re.IGNORECASE,
)
QUESTION_START = re.compile(r"^(?:как|где|когда|зачем|почему|что|какой|какая|можно ли|а можно|вы|ты)\b")
REQUEST_START = re.compile(
    r"^(?:покаж(?:и|ите)|откро(?:й|йте)|исправ(?:ь|ьте|ить)|измени(?:ть|те)?|поменя(?:й|йте|ть)|"
    r"сохран(?:и|ите|ить)|опублику(?:й|йте)|добав(?:ь|ьте|ить)|убер(?:и|ите)|постав(?:ь|ьте|ить)|верн(?:и|ите|уть))\b"
)


def confirmation(text):
    if text.rstrip().endswith("?"):
        return None
    words = normalize(text)
    if words in {"да", "да верни", "да сними", "да добавь", "да конечно", "подтверждаю", "конечно", "хорошо давай", "да пожалуйста"}:
        return True
    if words in {"нет", "нет спасибо", "не надо", "оставь как есть", "нет оставь как есть", "нет не надо", "нет пожалуйста"}:
        return False
    return None


def interpret(text):
    """Recognize short requests. Preserve the original text outside the request."""
    if not text or "\n" in text or len(text) > 360:
        return None
    raw = text.strip()
    is_question = raw.endswith("?")
    plain = normalize(raw)
    if not plain:
        return None
    if plain in PHRASE_ACTION:
        action = PHRASE_ACTION[plain]
        return Intent("question" if is_question and action in PUBLICATION_ACTIONS else action)

    raw = POLITE_END.sub("", POLITE_START.sub("", raw)).strip()
    words = normalize(raw)
    action = PHRASE_ACTION.get(words)
    if action:
        return Intent("question" if is_question and action in PUBLICATION_ACTIONS else action)

    open_match = OPEN.fullmatch(raw)
    if open_match:
        return Intent("open", open_match[1].strip())
    edit = FIELD_REQUEST.fullmatch(raw)
    if edit and not is_question:
        field = normalize(edit[1])
        return Intent("field", field + ("\n" + edit[2].strip() if edit[2] else ""))

    if re.fullmatch(r"(?:(?:хочу|хотела бы|давай(?:те)?|мне нужно|нужно) )?(?:написать|подготовить|создать|начать|добавить) (?:новую )?(?:статью|публикацию)", words):
        return Intent("new")
    if re.fullmatch(r"(?:покажи(?:те)?|покажешь|где|найди(?:те)?) (?:мои |все )?(?:черновики|черновики статей)", words) or words == "есть ли черновики":
        return Intent("drafts")
    if re.fullmatch(r"(?:покажи(?:те)? )?(?:мои )?(?:последние статьи|последние публикации|что опубликовано)", words):
        return Intent("latest")
    if re.fullmatch(r"(?:покажи(?:те)?|дай(?:те)? посмотреть|хочу посмотреть|можно посмотреть|как выглядит) (?:мне )?(?:эту )?стать(?:ю|я)(?: на сайте)?", words):
        return Intent("preview")
    if re.fullmatch(r"(?:скажи(?:те)? )?(?:все )?(?:фото|фотографии|снимки|альбом) (?:все )?(?:дошли|дошел|загрузились|загрузился|пришли|на месте)", words):
        return Intent("photos")
    if re.fullmatch(r"(?:что мне делать|подскажи(?:те)? что дальше|все ли готово|чего еще не хватает|проверь что есть)", words):
        return Intent("status")
    if re.fullmatch(r"(?:давай(?:те)? |предлагаю )?(?:пока )?(?:оставим|оставь(?:те)?|сохрани(?:те|ть)?) (?:ее |это |статью |перевод )?(?:как |в )?черновик(?:е|ом)?", words) and not is_question:
        return Intent("save_draft")
    if re.fullmatch(r"(?:давай(?:те)? |теперь |можно )?(?:опубликуй(?:те)?|опубликовать|публикуем) (?:эту )?(?:статью|перевод|ее|на сайте)", words) and not is_question:
        if words.startswith("можно "):
            return Intent("question")
        return Intent("publish")
    if re.fullmatch(r"(?:давай(?:те)? |теперь )?(?:сохрани(?:те|ть)?|сохраним) (?:эти )?(?:правки|изменения)", words) and not is_question:
        return Intent("save")
    if re.fullmatch(r"(?:пока |давай(?:те)? пока )?не (?:надо )?(?:публикуй(?:те)?|публиковать|будем публиковать)(?: (?:ее|статью|пока))?", words):
        return Intent("pause")
    if re.fullmatch(r"(?:покажи(?:те)?|можно посмотреть) (?:весь |полный )?текст(?: статьи)?", words):
        return Intent("text")
    if re.fullmatch(r"(?:(?:можно|хочу|давай(?:те)?|мне нужно) )?(?:добавь(?:те|ить)?|сделай(?:те|ть)?) (?:перевод|\w+ версию)(?: на \w+)?", words):
        return Intent("translation", words)
    if words in {"покажи как это выглядит", "можно посмотреть как это выглядит"}:
        return Intent("preview")
    if REQUEST_START.match(words) or (QUESTION_START.match(words) and is_question):
        return Intent("question")
    return None
