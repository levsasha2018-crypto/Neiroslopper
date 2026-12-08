import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from assistant import codex_assistant
from assistant.machine_control import Action, MachineSequence, validate_actions


class AssistantMachineTests(unittest.TestCase):
    def test_only_the_current_command_authorizes_motion(self):
        move = {'action': 'jog', 'x_mm': 1, 'y_mm': 0}
        self.assertEqual(validate_actions([move], 'Сдвинь каретку вправо на 1 мм'), (Action('jog', (1, 0)),))
        for text in ('Как сдвинуть каретку вправо?', '«Сдвинь каретку вправо»',
                     'Не сдвинь каретку вправо', 'Сдвинь рисунок вправо'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                validate_actions([move], text)

    def test_new_drawing_never_reuses_previous_paths(self):
        raw = {'kind': 'answer', 'explanation': 'Запуск', 'paths': [], 'actions': [{'action': 'draw'}]}
        with patch.object(codex_assistant.cloud_backend, 'generate', return_value=json.dumps(raw)):
            with self.assertRaisesRegex(ValueError, 'Старый рисунок'):
                codex_assistant.consult_chat('Нарисуй розу', lambda _: None, machine_control=True)

    def test_sequence_waits_then_stops_on_a_failed_move(self):
        callbacks, calls, notes = [], [], []
        app = SimpleNamespace(closed=False, connected=True, svg_loading=False,
                              controller=SimpleNamespace(busy=False),
                              root=SimpleNamespace(after_idle=callbacks.append),
                              get_feed=lambda **_: 200, note=notes.append,
                              submit=lambda name, **_: calls.append(name) or True)
        sequence = MachineSequence(app)
        sequence.start((Action('jog', (1, 0)), Action('jog', (0, 1)), Action('jog', (1, 0))))
        self.assertEqual(calls, ['jog'])
        sequence.done(sequence.ticket, True)
        callbacks.pop()()
        self.assertEqual(calls, ['jog', 'jog'])
        sequence.done(sequence.ticket, False)
        self.assertFalse(sequence.active)
        self.assertFalse(callbacks)
        self.assertIn('прервал', notes[-1])
