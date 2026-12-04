"""Recognize inline image requests and choose an existing generation preset."""

import re

_REQUEST_LEAD = (
    r"^(?:(?:please|bot|пожалуйста|бот|будь\s+ласка)[\s,:–—-]+)*"
    r"(?:(?:can\s+you|could\s+you|would\s+you|можешь|можете|можеш)[\s,]+"
    r"(?:(?:please|пожалуйста|будь\s+ласка)[\s,]+)?)?"
)
_SPEED = r"(?:quickly|asap|побыстрее|быстро|срочно|нашвидкуруч|швидко|терміново|на\s+скорую\s+руку)"
_ARTICLE = r"(?:(?:an?|the|this|that|me|эту|это|этот|данную|цю|це|цей)\s+)*"
_VISUAL_MODIFIER = (
    r"(?:(?:funny|abstract|detailed|realistic|photorealistic|watercolou?r|cute|digital|"
    r"смешн\w*|реалистичн\w*|фотореалистичн\w*|акварельн\w*|кумедн\w*|реалістичн\w*|фотореалістичн\w*)\s+){0,2}"
)
_IMAGE_OBJECT = (
    r"(?:image|picture|photo|drawing|painting|artwork|art|illustration|portrait|avatar|poster|cover|meme|"
    r"изображение|картинку|рисунок|арт|иллюстрацию|фото|фотку|картину|портрет|аватар|постер|обложку|мем|"
    r"зображення|картинку|малюнок|ілюстрацію|фото|світлину|картину|портрет|аватар|постер|обкладинку|мем)"
)
_EDIT_OBJECT = r"(?:image|photo|picture|portrait|фото|фот[ко][уаи]|картинк[уаие]|изображени[ея]|зображення|світлин[уаи]|сним[ко][ук])"
_IMAGE_COMMAND_RE = re.compile(
    _REQUEST_LEAD
    + rf"(?:(?P<speed>{_SPEED})\s+)?(?:"
    + r"(?:draw|paint|sketch|(?P<imagine>imagine)|нарисуй(?:те)?|рисуй(?:те)?|нарисовать|изобрази(?:те)?|изобразить|"
    + r"(?P<freeform_generate>сгенерируй(?:те)?|сгенерировать|згенеруй(?:те)?)|"
    + r"намалюй(?:те)?|намалювати|малюй(?:те)?|зобрази(?:те)?)\b"
    + r"|(?:generate|create|make|design|render|show|создай(?:те)?|создать|сделай(?:те)?|сделать|"
    + rf"покажи(?:те)?|створи(?:те)?|створити|зроби(?:те)?)\b(?=\s+{_ARTICLE}{_VISUAL_MODIFIER}{_IMAGE_OBJECT}\b))",
    re.IGNORECASE,
)
_IMAGE_PREFIX_RE = re.compile(
    _REQUEST_LEAD
    + r"(?P<mode>image|picture|draw|imagine|арт|art|illustration|картинка|изображение|рисунок|"
    + r"зображення|малюнок|постер|poster|мем|meme)\s*:\s*",
    re.IGNORECASE,
)
_BARE_IMAGE_RE = re.compile(
    r"^(?:(?:an?|the)\s+)?(?:portrait|poster|illustration)\s+(?:of|for|with|showing)\b"
    r"|^(?:портрет|постер|афиша|афіша|ілюстрація|иллюстрация)\s+(?:для|с|со|з|із|про|о|об|на)\b",
    re.IGNORECASE,
)
_NONVISUAL_DRAW_RE = re.compile(
    r"^(?:(?:an?|the)\s+)?(?:conclusion|inference|analogy|comparison|distinction|attention|"
    r"(?:picture|portrait)\s+in\s+words|up\s+(?:a\s+)?(?:plan|contract|list)|by\s+lot|"
    r"вывод|итог|аналогию|сравнение|внимание|висновок|увагу|словами|"
    r"(?:картину|портрет)\s+словами|(?:в|у)\s+текст[еі])\b",
    re.IGNORECASE,
)
_IMAGINE_TEXT_RE = re.compile(
    r"^(?:if|that|you|we|what|how|why|(?:an?\s+)?(?:conversation|scenario|hypothetical))\b", re.IGNORECASE
)
_GENERATE_TEXT_RE = re.compile(
    r"^(?:парол\w*|письм\w*|лист(?:а|и)?|код\w*|скрипт\w*|текст\w*|реферат\w*|"
    r"стих\w*|вірш\w*|реченн\w*|разговор|беседу|розмову|повідомленн\w*|сообщени\w*|"
    r"описани\w*|опис|список|перелік|иде[юияй]|іде[юїяй]|заголов\w*|названи\w*|назв[уаи]|промпт\w*)\b",
    re.IGNORECASE,
)
_EDIT_RE = re.compile(
    _REQUEST_LEAD
    + r"(?:(?:edit|правка|редагування)\s*:\s*|"
    + r"(?:edit|change|modify|add|remove|replace|inpaint|enhance|retouch|touch\s+up|crop|upscale|erase|"
    + r"измени(?:те)?|поменяй(?:те)?|отредактируй(?:те)?|добавь(?:те)?|убери(?:те)?|замени(?:те)?|перекраси(?:те)?|"
    + r"улучши(?:те)?|подправь(?:те)?|ретушируй(?:те)?|обрежь(?:те)?|вырежи(?:те)?|удали(?:те)?|сотри(?:те)?|"
    + r"зміни(?:те)?|відредагуй(?:те)?|додай(?:те)?|заміни(?:те)?|видали(?:те)?|прибери(?:те)?|"
    + r"покращ(?:и|іть)?|обріж(?:те)?|виріж(?:те)?)\b"
    + rf"(?=\s+{_ARTICLE}(?:{_EDIT_OBJECT}|background|фон|задний\s+план|задній\s+план|тло)\b"
    + rf"|\s+[^.!?\n]{{0,80}}\b(?:from|to|in|on|на|с|со|в|у|из|з|із)\s+{_ARTICLE}{_EDIT_OBJECT}\b))",
    re.IGNORECASE,
)
_QUOTES_RE = re.compile(r"«[^»\n]+»|“[^”\n]+”|„[^“\n]+“|\"[^\"\n]+\"|(?<!\w)'[^'\n]+'(?!\w)")
_MEME_RE = re.compile(
    r"^(?:(?:a|an|the|смешной|веселий|кумедний|funny)\s+)*(?:meme|мем)\b"
    r"|\b(?:in\s+(?:a\s+)?meme\s+style|as\s+a\s+meme|в\s+стиле\s+мема|у\s+стилі\s+мема)\b",
    re.IGNORECASE,
)
_LETTERING_RE = re.compile(
    r"\b(?:with\s+(?:(?:an?|the)\s+)?(?:words?|text|caption|lettering|inscription)|text\s+(?:that\s+)?reads?|"
    r"с\s+(?:надписью|текстом|подписью)|з\s+(?:написом|текстом|підписом))\b"
    r"|\b(?:надпись|подпись|напис|підпис|caption|lettering)\s*:"
    r"|\b(?:write|напиши|підпиши|сделай\s+надпись|зроби\s+напис)\b[^\n.!?]{0,64}"
    r"\b(?:on\s+(?:the\s+)?(?:sign|poster|image)|на\s+(?:вывеске|постере|картинке|плакате|вивісці|малюнку|зображенні))\b",
    re.IGNORECASE,
)
_SPEED_PROMPT_RE = re.compile(
    rf"^(?:very\s+|очень\s+|дуже\s+)?{_SPEED}\b|[,;]\s*(?:(?:but|но|але)\s+)?{_SPEED}\s*[.!]?$",
    re.IGNORECASE,
)
_ART_MEDIUM = (
    r"(?:watercolou?rs?|oil\s+painting|gouache|pastel|pixel\s+art|anime(?:\s+style)?|impressionis\w*|"
    r"illustration|акварел\w*|гуаш\w*|пастел\w*|импрессионизм\w*|імпресіонізм\w*|"
    r"пиксельн(?:ый|ом)\s+арт|піксельн(?:ий|ому)\s+арт|аниме|аніме|иллюстраци\w*|ілюстраці\w*)"
)
_ART_RE = re.compile(
    rf"(?:^\s*{_ARTICLE}{_VISUAL_MODIFIER}|[,;:]\s*{_ARTICLE}|\b(?:in|using|as|в\s+стиле|у\s+стилі|[ву])\s+{_ARTICLE})"
    rf"{_ART_MEDIUM}\b|\b(?:акварелью|аквареллю|гуашью|гуашшю|маслом|олійними\s+фарбами)\s*[.!]?$",
    re.IGNORECASE,
)
_QUALITY_RE = re.compile(
    r"\b(?:photoreal\w*|photo-real\w*|realistic|high[-\s]quality|ultra[-\s]detailed|detailed|8k|"
    r"детальн\w*|детализирован\w*|деталізован\w*|фотореал\w*|реалистичн\w*|реалістичн\w*|"
    r"высок(?:ого|ое|ом)\s+качеств\w*|висок(?:ої|ою)\s+якост\w*)\b",
    re.IGNORECASE,
)
_PLACEMENT_RE = re.compile(
    r"\b(?:слева|справа|в\s+центре|на\s+переднем\s+плане|на\s+заднем\s+плане|"
    r"ліворуч|праворуч|[ву]\s+центрі|на\s+передньому\s+плані|на\s+задньому\s+плані|"
    r"(?:on\s+the\s+)?(?:left|right)\s+side|on\s+the\s+(?:left|right)|in\s+the\s+(?:center|centre|middle)|"
    r"in\s+the\s+(?:foreground|background))\b",
    re.IGNORECASE,
)


def parse_inline_query(query: str) -> dict:
    """Preserve the user's prompt and select a preset only for image intent."""
    user_query = query.strip()
    if not user_query:
        return {}

    edit = _EDIT_RE.match(user_query)
    prefix = _IMAGE_PREFIX_RE.match(user_query)
    command = _IMAGE_COMMAND_RE.match(user_query)
    bare_image = not user_query.endswith("?") and _BARE_IMAGE_RE.match(user_query)
    media_intent = bool(edit or prefix or command or bare_image)
    command_text = user_query[command.end() :].strip(" ,:-–—.!") if command else ""
    figurative_command = command and (
        _NONVISUAL_DRAW_RE.match(command_text)
        or (command.group("imagine") and _IMAGINE_TEXT_RE.match(command_text))
        or (command.group("freeform_generate") and _GENERATE_TEXT_RE.match(command_text))
    )
    if not media_intent or (figurative_command and not (edit or prefix)):
        return {
            "is_image_intent": False,
            "stripped_prompt": user_query,
            "has_edit_intent": False,
            "has_quoted_text": False,
        }

    prompt = (user_query[prefix.end() :].strip() if prefix else command_text) or user_query
    kind = prefix.group("mode").casefold() if prefix else ""
    if kind in {"meme", "мем", "poster", "постер", "illustration"} and prompt != user_query:
        prompt = user_query
    controls = _QUOTES_RE.sub(" ", prompt)
    placements = {" ".join(match[0].casefold().split()) for match in _PLACEMENT_RE.finditer(controls)}
    if edit:
        preset = "img_edit"
    elif kind in {"meme", "мем"} or _MEME_RE.search(controls) or _LETTERING_RE.search(controls):
        preset = "img_meme"
    elif (command and command.group("speed")) or _SPEED_PROMPT_RE.search(controls):
        preset = "img_turbo"
    elif kind in {"art", "арт", "illustration"} or _ART_RE.search(controls):
        preset = "img_art"
    elif _QUALITY_RE.search(controls) or len(placements) >= 2:
        preset = "img_smart"
    else:
        preset = "img_turbo"
    return {
        "is_image_intent": True,
        "stripped_prompt": prompt,
        "has_edit_intent": bool(edit),
        "has_quoted_text": bool(_QUOTES_RE.search(prompt)),
        "preset": preset,
    }
