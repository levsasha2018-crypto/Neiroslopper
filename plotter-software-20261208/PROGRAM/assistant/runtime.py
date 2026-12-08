"""Send assistant requests to Codex and validate returned editor plans."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import threading
import time
from typing import Callable, Mapping

from . import codex_assistant, cloud_backend
from .planner import Plan
from .project_answers import sheet_dimensions
from .verified import consult

EXAMPLES = (
    "По центру",
    "Поверни рисунок на 90 градусов",
    "Ширина рисунка 80 мм",
    "Уменьши рисунок до 50%",
    "Впиши рисунок с полями 5 мм",
    "Отрази рисунок по горизонтали",
    "Сдвинь рисунок вправо на 5 мм",
    "Напиши привет высотой 2 мм",
    "Напиши печатными «Привет Hello» высотой 5 мм",
    "Добавь рамку с отступом 3 мм",
    "Создай линейку длиной 50 мм",
    "Создай тест точности размером 20 мм",
    "Напиши привет в левом верхнем углу листа",
    "Сколько времени займёт рисование?",
    "Что сейчас загружено?",
    "Сделай надпись в 5 раз больше",
    "Нарисуй маленькую гору и солнце над ней",
    "Напиши «Привет» по центру и добавь рамку с отступом 3 мм",
)
@dataclass
class Reply:
    text: str
    plan: Plan | None = None
    source: str = "Проверенная программа"
    elapsed_s: float = 0.0
    context_request: str = ""
    waiting_field: str = ""
    corrects_previous: bool = False
    waiting_edit: dict = field(default_factory=dict)
    selection_id: str | None = None
    select_all: bool = False
    variants: list = field(default_factory=list)
    studio_base: dict | None = None
    template_name: str = ''
    llm_metrics: list = field(default_factory=list)
    validation_error: str = ''
    added_paths: list | None = None
    actions: tuple = ()
    after_scan: bool = False


def preview_cancel(prompt: str) -> str | None:
    """Closed grammar for cancelling a proposal, never motion or applied edits.

    Quoted text and longer/compound requests intentionally do not match.
    """
    if not isinstance(prompt, str):
        return None
    text = re.sub(r'\s+', ' ', prompt.casefold().replace('ё', 'е')).strip()
    if not re.fullmatch(r'(?:пожалуйста[, ]+)?(?:отмена|отмени|не надо|передумал|передумала|'
                        r'отмен(?:и|ить) (?:это )?(?:предложение|черновик|запрос)|'
                        r'убери (?:это )?предложение)(?:[, ]+пожалуйста)?[.!]?', text):
        return None
    return ('Отменён только запрос и неприменённое предложение. Подтверждённый эскиз сохранён. '
            'Это не СТОП станка и не отмена уже применённой правки.')


class Assistant:
    def __init__(self, data_dir=None):
        self.data_dir = data_dir

    @cloud_backend.scoped_answer
    def answer(self, prompt: str, state: Mapping, *, use_llm: bool = True,
               allow_creative: bool = True,
               cancel: threading.Event | None = None,
               on_chunk: Callable[[str], None] | None = None) -> Reply:
        from .creative_planner import route

        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 1800:
            return Reply("Введите команду или вопрос до 1800 знаков.", source="Ошибка ввода")
        if cancel is not None and cancel.is_set():
            return Reply("Запрос отменён.")
        if not use_llm:
            return Reply("Для обработки команды нужен Codex.", source="Codex · ответ не получен")

        reference = state.get("web_drawing")
        can_edit = (allow_creative and "editor_paths" in state and not state.get("busy")
                    and sheet_dimensions(state) is not None)
        # Pictures use the same SVG response as follow-up edits. The legacy
        # eight-operation schema cannot express a detailed illustration and
        # made fresh drawings depend on geometry from the previous sheet.
        if can_edit and reference and not state.get('machine_control'):
            try:
                result = route(prompt, state, cancel=cancel, reference=reference)
            except (ValueError, OSError) as exc:
                return Reply(str(exc), source="Codex · ответ не получен")
            if result is not None:
                return Reply(result.text, plan=result.plan, source=result.source,
                             context_request=prompt if result.plan else state.get("last_preview_request", ""),
                             validation_error=result.validation_error)

        checked = consult(prompt, state)
        return self._ask_codex(prompt, state, checked, cancel, on_chunk, allow_preview=can_edit)

    def _ask_codex(self, prompt, state, checked, cancel, on_chunk, *, allow_preview=False):
        from .chat_context import bounded_history, chat_snapshot
        from .saved_chat import load

        started = time.perf_counter()
        try:
            editor_state = state
            if not allow_preview and 'editor_paths' in state:
                editor_state = {key: value for key, value in state.items() if key != 'editor_paths'}
            answer = codex_assistant.consult_chat(prompt, on_chunk or (lambda _: None), cancel,
                state=chat_snapshot(state), history=bounded_history(state.get('chat_history', ())),
                resume_thread=load(self.data_dir), verified=checked, editor_state=editor_state,
                **({'machine_control': True, 'original_prompt': state.get('original_user_prompt', prompt)}
                   if state.get('machine_control') else {}))
            if answer.get('cancelled'):
                return Reply('Запрос отменён.')
            return Reply(answer['answer'], plan=answer.get('plan'), source=answer['source'],
                         added_paths=answer.get('added_paths'), actions=answer.get('actions', ()),
                         after_scan=answer.get('after_scan', False),
                         elapsed_s=time.perf_counter() - started,
                         context_request=prompt if answer.get('plan') is not None else state.get('last_preview_request', ''),
                         waiting_field=state.get('awaiting_text_field', ''),
                         waiting_edit={key: state[key] for key in ('awaiting_text_request', 'awaiting_text_target') if key in state})
        except (ValueError, OSError) as exc:
            if cancel is not None and cancel.is_set():
                return Reply('Запрос отменён.')
            detail = str(exc) if isinstance(exc, ValueError) else 'Не удалось прочитать привязку чата.'
            return Reply(detail, source='Codex · ответ не получен')
