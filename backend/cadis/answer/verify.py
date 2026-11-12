"""Claim verification (Phase 3, ADR-017).

Task 3.2 needs only the first step of Check 1: find a model's quote in the
source text and return its exact character offsets, ignoring differences in
whitespace, quote marks, dashes and (as a second try) letter case. Task 3.3
adds fuzzy matching ("no new words"), NLI entailment and the number rule.
"""

_CHAR_MAP = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-",
    " ": " ", " ": " ", " ": " ",
})


def normalise(text: str, *, fold_case: bool = False) -> tuple[str, list[int]]:
    """``text`` with quote marks/dashes unified and whitespace runs collapsed
    to one space, plus, for each output character, its index in ``text``."""
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        ch = ch.translate(_CHAR_MAP)
        if ch.isspace():
            if out and out[-1] == " ":
                continue
            ch = " "
        if fold_case:
            ch = ch.casefold()
        for c in ch:                      # casefold can expand one char ("ß" → "ss")
            out.append(c)
            index.append(i)
    return "".join(out), index


def locate_quote(quote: str, text: str) -> tuple[int, int] | None:
    """``(start, end)`` of ``quote`` in ``text`` after normalisation, or ``None``.

    ``text[start:end]`` is the exact source wording, so callers should cite
    that rather than the model's copy of it.
    """
    for fold in (False, True):
        needle = normalise(quote, fold_case=fold)[0].strip()
        if not needle:
            return None
        hay, index = normalise(text, fold_case=fold)
        i = hay.find(needle)
        if i >= 0:
            return index[i], index[i + len(needle) - 1] + 1
    return None
