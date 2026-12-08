"""Recognize explicit permission to draw; Codex still creates every drawing."""
import re

# A mistyped final ё is common on the panel keyboard. It must not turn an
# otherwise explicit drawing request into a text-only conversation.
_DRAW = re.compile(r"^\s*(?:пожалуйста[, ]+)?(?:нарису[йё](?:те)?|рисуй(?:те)?)\s+(\S.+)$", re.I)
_PREVIEW = re.compile(r"\b(?:предпросмотр\w*|эскиз\w*|набросок|только покажи|на экране|на пробном листе|без (?:запуска|плоттера|печати|движения)|не (?:надо |нужно )?(?:печат\w*|рисова\w*|рисуй|запуска\w*|отправля\w*))\b", re.I)
def draw_subject(prompt):
    match = _DRAW.fullmatch(prompt.strip())
    if not match or "?" in prompt or _PREVIEW.search(prompt):
        return None
    return match[1].strip(" .!")
