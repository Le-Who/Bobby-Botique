"""Local typo scoring shared by Crocodile and Daily Trivia."""

LATIN_TO_CYRILLIC = str.maketrans("aceopxykmthb", "асеорхукмтнв")


def allowed_edits(length: int) -> int:
    return 0 if length <= 4 else 1 if length <= 7 else 2
