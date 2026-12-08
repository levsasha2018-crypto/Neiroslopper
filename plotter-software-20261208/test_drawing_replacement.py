"""Regression for the actual Vader request on a newly calibrated 50 x 40 sheet."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'PROGRAM'))
from assistant import cloud_backend, creative_planner
from assistant.draw_command import draw_subject
from assistant.free_preview import execute_preview_program
from assistant.planner import transform_paths
from assistant.preview import snapshot
from assistant.runtime import Assistant
from dwin_assistant import DONE, ERROR, PanelAssistant
from test_dwin_assistant import FakeVoice


OLD_PATHS = (((7., 4.), (43., 46.)),)
STATE = {'sheet_width': 50., 'sheet_height': 40., 'busy': False,
         'editor_paths': OLD_PATHS, 'pen_lift_enabled': True, 'pen_lift_ready': True}


class DrawingReplacementTests(unittest.TestCase):
    def test_panel_followup_sends_geometry_to_codex_and_draws_only_new_details(self):
        prompt = 'ТЕПЕРЬ ДОБАВЬ ЕЙ ПЫШНОСТИ И ДЕТАЛЕЙ ПРЯМО ПОВЕРХ УЖЕ НАРИСОВАННОГО ВЗЯВ ЕГО ЗА ОСНОВУ'
        old = (((19., 45.), (27., 17.), (29., 17.), (25., 45.), (19., 45.)),)
        state = {**STATE, 'sheet_height': 50., 'editor_paths': old}
        before = snapshot(state, old, ('palm-followup',))
        drawings, events = [], []
        def draw(current, plan, *, added_paths=None):
            complete = transform_paths(current.paths, plan, 50, 50)
            self.assertEqual(complete[:len(old)], [list(path) for path in old])
            self.assertEqual(complete[len(old):], added_paths)
            drawings.append(added_paths)
            return True, 'Новые детали отправлены.'
        panel = PanelAssistant(lambda *e: events.append(e), assistant=Assistant(),
                               voice_factory=FakeVoice, draw_plan=draw)
        self.addCleanup(panel.close)
        response = json.dumps({'kind': 'append', 'explanation': 'Добавлены листья и прожилки.',
                               'paths': ['M27 17 Q30 8 40 10', 'M25 22 L27 24']})
        with patch.object(cloud_backend, 'generate', return_value=response) as codex:
            panel.start(3, prompt, before)
            deadline = time.monotonic() + 2
            while panel.busy and time.monotonic() < deadline:
                panel.pump()
                time.sleep(.001)
        self.assertFalse(panel.busy)
        self.assertEqual(len(drawings), 1)
        self.assertEqual(len(drawings[0]), 2)
        self.assertEqual(events[-1], (3, DONE, 'Новые детали отправлены.'))
        rules = codex.call_args.args[0][0]['content']
        self.assertIn('M19.000 45.000', rules)
        self.assertNotIn('до 112 знаков', rules)
        self.assertEqual(codex.call_args.args[0][-1]['content'], prompt)

    def test_motion_submission_uses_only_added_paths_and_keeps_complete_editor(self):
        from app import App
        from geometry import Sheet
        submitted = []
        old = [[(1, 1), (8, 8)]]
        added = [[(3, 4), (6, 7)]]
        app = SimpleNamespace(connected=True, zero=True, sheet=Sheet(50, 50),
                              paths=old + added, get_feed=lambda **kw: 1000,
                              submit=lambda action, **kw: submitted.append((action, kw)) or True,
                              progress={})
        self.assertTrue(App.start_job(app, 'draw', paths_override=added))
        self.assertEqual(submitted[0][1]['paths'], added)
        self.assertEqual(app.paths, old + added)

    def test_actual_rejected_vader_is_valid_after_replacing_old_picture(self):
        proposal = json.loads((ROOT / 'test_data/vader-rejected-response.json').read_text(encoding='utf-8'))
        original = deepcopy(proposal)
        reply = creative_planner.validate('НАРИСУЙ ДАРТА ВЕЙДЕРА', proposal, STATE)
        paths = transform_paths(OLD_PATHS, reply.plan, 50, 40)
        self.assertEqual(len(paths), 8)
        self.assertEqual(max(y for path in paths for _, y in path), 35)
        self.assertEqual(proposal, original)
        self.assertEqual(OLD_PATHS[0][-1][1], 46)

    def test_replacement_does_not_disable_validation_of_retained_or_new_paths(self):
        valid = {'kind': 'polyline', 'parameters': {'points': [[3, 3], [15, 12]], 'mode': 'replace'}}
        self.assertEqual(execute_preview_program(OLD_PATHS, [valid], 50, 40), [[(3., 3.), (15., 12.)]])
        appended = deepcopy(valid)
        appended['parameters']['mode'] = 'append'
        outside = deepcopy(valid)
        outside['parameters']['points'][1][1] = 45
        for operations in ([appended], [outside], [outside, valid],
                           [{'kind': 'scale', 'parameters': {'percent': 50}}, valid]):
            with self.subTest(operations=operations), self.assertRaises(ValueError):
                execute_preview_program(OLD_PATHS, operations, 50, 40)

    def test_panel_typo_is_a_drawing_command_but_questions_and_preview_are_not_launches(self):
        self.assertEqual(draw_subject('НАРИСУЁ ДАРТА ВЕЙДЕРА'), 'ДАРТА ВЕЙДЕРА')
        self.assertEqual(draw_subject('Нарисуй Дарта Вейдера'), 'Дарта Вейдера')
        for prompt in ('Не рисуй Дарта Вейдера', 'Как нарисовать Дарта Вейдера?',
                       'Нарисуй Дарта Вейдера?', 'Нарисуй Дарта Вейдера только на экране'):
            self.assertIsNone(draw_subject(prompt))

    def test_new_picture_uses_codex_svg_and_preserves_more_than_eight_strokes(self):
        strokes = [f'M10 {y} Q25 {y+2} 40 {y}' for y in range(5, 30, 2)]
        output = json.dumps({'kind': 'preview', 'explanation': 'Шлем Вейдера', 'paths': strokes})
        with patch.object(cloud_backend, 'generate', return_value=output) as codex:
            reply = Assistant().answer('НАРИСУЙ ДАРТА ВЕЙДЕРА', STATE)
        codex.assert_called_once()
        self.assertEqual(codex.call_args.kwargs['channel'], 'chat')
        self.assertEqual(set(codex.call_args.kwargs['output_schema']['properties']),
                         {'kind', 'explanation', 'paths'})
        self.assertEqual(len(transform_paths(OLD_PATHS, reply.plan, 50, 40)), len(strokes))

    def test_typo_passes_through_real_panel_runtime_and_draws_only_on_ui_thread(self):
        ui_thread = threading.get_ident()
        results, drawings = [], []

        def draw(before, plan):
            paths = transform_paths(before.paths, plan, 50, 40)
            drawings.append((paths, threading.get_ident()))
            return True, 'Рисование запущено.'

        panel = PanelAssistant(lambda *event: results.append(event), assistant=Assistant(),
                               voice_factory=FakeVoice, draw_plan=draw)
        self.addCleanup(panel.close)
        output = json.dumps({'kind': 'preview', 'explanation': 'Дарт Вейдер',
                             'paths': ['M10 30 Q25 3 40 30 Z']})
        before = snapshot(STATE, OLD_PATHS, ('vader-regression',))
        with patch.object(cloud_backend, 'generate', return_value=output) as codex:
            self.assertTrue(panel.start(1, 'НАРИСУЁ ДАРТА ВЕЙДЕРА', before))
            deadline = time.monotonic() + 2
            while panel.busy and time.monotonic() < deadline:
                panel.pump()
                time.sleep(.001)
        self.assertFalse(panel.busy)
        self.assertEqual(len(drawings), 1)
        self.assertEqual(drawings[0][1], ui_thread)
        self.assertEqual(results[-1], (1, DONE, 'Рисование запущено.'))
        self.assertNotIn(ERROR, [e[1] for e in results])
        self.assertNotIn('до 112 знаков', codex.call_args.args[0][0]['content'])
        self.assertEqual(codex.call_args.args[0][-1]['content'], 'НАРИСУЁ ДАРТА ВЕЙДЕРА')


if __name__ == '__main__':
    unittest.main()
