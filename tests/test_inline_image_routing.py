import pytest

from app.handlers.inline_image_routing import parse_inline_query


@pytest.mark.parametrize(
    ("query", "preset"),
    [
        ("Нарисуй кота в очках", "img_turbo"),
        ("Сгенерируй кота", "img_turbo"),
        ("Нарисуй кота, добавь ему очки", "img_turbo"),
        ("Нарисуй пустой постер", "img_turbo"),
        ("Нарисуй список покупок на листе бумаги", "img_turbo"),
        ("Создай изображение магазина с плакатом на витрине", "img_turbo"),
        ("Представь плакат", None),
        ("Нарисуй кота по мотивам картины «Детальный портрет»", "img_turbo"),
        ('Draw a shirt with texture and the label "Anime" in the reference name', "img_turbo"),
        ("Draw a dog holding a book about watercolor", "img_turbo"),
        ("Draw a cat in glasses; remove the background from the photo", "img_turbo"),
        ("Could you please draw a cat in glasses?", "img_turbo"),
        ("Draw you and me at the beach", "img_turbo"),
        ("Imagine a lighthouse", "img_turbo"),
        ("Draw an empty poster", "img_turbo"),
        ("A poster for the moon festival", "img_turbo"),
        ("Намалюй кота в окулярах", "img_turbo"),
        ("Згенеруй кота", "img_turbo"),
        ("Швидко намалюй маяк в акварелі", "img_turbo"),
        ("Нарисуй площадь: слева музыкант, в центре фонтан, справа велосипедист", "img_smart"),
        ("Draw a square, with a musician on the left and a fountain in the middle", "img_smart"),
        ("Намалюй площу: ліворуч кіт, праворуч велосипедист", "img_smart"),
        ("Сгенерируй фотореалистичный портрет кота", "img_smart"),
        ("Create a photorealistic image of a cat", "img_smart"),
        ("Draw a detailed watercolor of a cat", "img_art"),
        ("Создай акварельную иллюстрацию маяка", "img_art"),
        ("Нарисуй кота акварелью", "img_art"),
        ("Намалюй кота аквареллю", "img_art"),
        ("Draw a cat in pixel art", "img_art"),
        ("Art: a cat on a roof", "img_art"),
        ("Нарисуй кота с надписью «Привет»", "img_meme"),
        ('Draw a sign with the word "HI"', "img_meme"),
        ('Draw a poster, write "GO" on the sign', "img_meme"),
        ("Make a funny meme about the weather", "img_meme"),
        ("Створи зображення з написом «Привіт»", "img_meme"),
        ("Измени фото", "img_edit"),
        ("Удали фон с фото", "img_edit"),
        ("Прибери фон зі світлини", "img_edit"),
        ("Replace the sky in this photo", "img_edit"),
        ("Edit: put glasses on my cat", "img_edit"),
        ("Пароль можно менять каждый день?", None),
        ("Сгенерируй пароль из 12 символов", None),
        ("Сгенерируй письмо другу", None),
        ("Сгенерируй код на Python", None),
        ("Сгенерируй идею для постера", None),
        ("Згенеруй текст для афіші", None),
        ("Згенеруй повідомлення колезі", None),
        ("Imagine you are my teacher", None),
        ("Imagine if we moved tomorrow", None),
        ("Draw a conclusion from this data", None),
        ("Could you explain how to draw a cat?", None),
        ("Нарисуй словами обстановку этой встречи", None),
        ("Что такое постер?", None),
        ("Сколько стоит отредактировать фото?", None),
        ("Poster for what event?", None),
        ("drawing lessons near me", None),
    ],
)
def test_routes_image_requests_without_reclassifying_text_queries(query, preset):
    parsed = parse_inline_query(query)
    assert parsed["is_image_intent"] == (preset is not None)
    assert parsed.get("preset") == preset


@pytest.mark.parametrize(
    ("query", "prompt"),
    [
        ("Нарисуй кота с надписью «Привет»", "кота с надписью «Привет»"),
        ("Could you please draw a cat in glasses?", "a cat in glasses?"),
        ("Створи малюнок соняшника", "малюнок соняшника"),
        ("Edit: put glasses on my cat", "Edit: put glasses on my cat"),
        ("Meme: a pumpkin driving a taxi", "Meme: a pumpkin driving a taxi"),
    ],
)
def test_keeps_subject_in_prompt_and_does_not_invent_image_inputs(query, prompt):
    assert parse_inline_query(query)["stripped_prompt"] == prompt
