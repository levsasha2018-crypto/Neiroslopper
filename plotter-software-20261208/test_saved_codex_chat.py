"""Questions use the selected Codex chat and editor commands keep their normal path."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'PROGRAM'))
from assistant import cloud_backend, saved_chat
from assistant.runtime import Assistant
from assistant.verified import VIRTUAL_EDITOR


THREAD = '01234567-89ab-cdef-0123-456789abcdef'


class SavedChatTests(unittest.TestCase):
    def test_binding_is_local_and_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(saved_chat.load(directory))
            saved_chat.save(directory, f'codex://threads/{THREAD}')
            self.assertEqual(saved_chat.load(directory), THREAD)
            with self.assertRaises(ValueError):
                saved_chat.save(directory, 'https://chatgpt.com/s/cx_example')
            self.assertEqual(saved_chat.load(directory), THREAD)
            saved_chat.save(directory, '')
            self.assertIsNone(saved_chat.load(directory))

    def test_resume_uses_saved_chat_and_does_not_create_an_ephemeral_thread(self):
        args = cloud_backend.command('codex', '.', None, effort='xhigh', resume_thread=THREAD)
        self.assertEqual(args[-3:], ['resume', THREAD, '-'])
        self.assertNotIn('--ephemeral', args)
        self.assertIn('model_reasoning_effort="xhigh"', args)
        self.assertIn('read-only', args)

    def test_bound_chat_gets_dwin_diagnostics_and_followups(self):
        with tempfile.TemporaryDirectory() as directory:
            saved_chat.save(directory, THREAD)
            with patch.object(cloud_backend, 'generate', return_value='Проверьте связь с ПК.') as generate:
                reply = Assistant(directory).answer('Почему кнопка «Лист» на DWIN ничего не показывает?',
                    {'machine_profile': 'mks_dlc32_fluidnc', 'board_revision': '2.2', 'panel_reply': True})
        self.assertIsNone(reply.plan)
        self.assertEqual(reply.source, 'Привязанный чат Codex')
        self.assertEqual(generate.call_args.kwargs['resume_thread'], THREAD)
        self.assertIn('до 112 знаков', generate.call_args.args[0][0]['content'])
        self.assertIn('кнопка «Лист»', generate.call_args.args[0][-1]['content'])

    def test_editor_command_uses_bound_chat(self):
        with tempfile.TemporaryDirectory() as directory:
            saved_chat.save(directory, THREAD)
            result = json.dumps({'kind': 'preview', 'explanation': 'Поворот', 'paths': ['M2 3 L2 7']})
            with patch.object(cloud_backend, 'generate', return_value=result) as generate:
                reply = Assistant(directory).answer('Поверни рисунок на 90 градусов',
                                                    {**VIRTUAL_EDITOR, 'editor_paths': [[(2, 3), (6, 3)]]})
        self.assertIsNotNone(reply.plan)
        generate.assert_called_once()
        self.assertEqual(generate.call_args.kwargs['resume_thread'], THREAD)

    def test_busy_bound_chat_is_never_silently_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            saved_chat.save(directory, THREAD)
            with patch.object(cloud_backend, 'generate', side_effect=cloud_backend.ChatBusy('Чат занят.')) as generate:
                reply = Assistant(directory).answer('А если он пуст?', {})
        self.assertIn('ответ не получен', reply.source)
        self.assertIn('Чат занят', reply.text)
        self.assertEqual(generate.call_args.kwargs['resume_thread'], THREAD)
        generate.assert_called_once()

    def test_busy_writer_is_retried_only_into_the_same_thread(self):
        messages = [{'role': 'system', 'content': 'Правила'}, {'role': 'user', 'content': 'Что это?'}]
        with patch.object(cloud_backend, '_generate', side_effect=[cloud_backend.ChatBusy(), 'Ответ']) as call, \
             patch.object(cloud_backend.time, 'sleep'):
            self.assertEqual(cloud_backend.generate(messages, channel='chat', resume_thread=THREAD), 'Ответ')
        self.assertEqual([item.kwargs['resume_thread'] for item in call.call_args_list], [THREAD, THREAD])

    def test_old_templates_now_go_through_codex_even_without_binding(self):
        for prompt in ('Помощь', 'Что сейчас загружено?', 'Сколько будет 2+2?', 'Отмени предложение',
                       'Почему G-code не идёт?', 'А USB точно так?', 'это не то'):
            with self.subTest(prompt=prompt), patch.object(cloud_backend, 'generate', return_value='От Codex') as generate:
                reply = Assistant().answer(prompt, {})
                self.assertEqual(reply.text, 'От Codex')
                self.assertEqual(generate.call_args.kwargs['channel'], 'chat')

    def test_error_after_sending_is_not_retried_in_a_new_chat(self):
        with tempfile.TemporaryDirectory() as directory:
            saved_chat.save(directory, THREAD)
            with patch.object(cloud_backend, 'generate', side_effect=cloud_backend.CloudError('Операция прервана.')) as generate:
                reply = Assistant(directory).answer('Почему это случилось?', {})
        self.assertIn('ответ не получен', reply.source)
        generate.assert_called_once()

    def test_structured_request_keeps_the_actual_connection_error(self):
        with tempfile.TemporaryDirectory() as directory:
            saved_chat.save(directory, THREAD)
            with patch.object(cloud_backend, '_generate', side_effect=cloud_backend.CloudError('Операция прервана.')) as generate:
                reply = Assistant(directory).answer('Подготовь два круга по разным углам',
                                                    VIRTUAL_EDITOR, allow_creative=False)
        self.assertIn('Операция прервана', reply.text)
        self.assertEqual(generate.call_args.kwargs['channel'], 'chat')
        self.assertEqual(generate.call_args.kwargs['resume_thread'], THREAD)
        generate.assert_called_once()


if __name__ == '__main__':
    unittest.main()
