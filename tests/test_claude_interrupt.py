import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'skills/orchestrate/scripts/claude_task.py'
spec = importlib.util.spec_from_file_location('claude_task', SOURCE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class InterruptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.json'
        self.state = dict(task='test', status='running', generation='gen', turn='turn',
                          pane_id='%1', session_id='session', submitted=True,
                          requests={}, background_tasks=[], session_crons=[])
        m.save(self.path, self.state)
        self.args = SimpleNamespace(command='interrupt', turn='turn')
        self.own = patch.object(m, 'owns_pane', return_value=True).start()
        self.ready = patch.object(m, 'require_paste_ready').start()
        self.runtime = patch.object(m, 'runtime_status', return_value='busy').start()
        self.tmux = patch.object(m, 'tmux').start()
        self.addCleanup(patch.stopall)

    def test_interrupt_is_once_and_waits_for_idle_without_stop_hook(self):
        first = m.manage(self.args, self.path)
        self.assertEqual(first['status'], 'interrupting')
        m.manage(self.args, self.path)
        self.tmux.assert_called_once_with('send-keys', '-t', '%1', 'Escape')
        self.runtime.return_value = 'idle'
        status = m.manage(SimpleNamespace(command='status'), self.path)
        self.assertEqual(status['status'], 'interrupted')
        self.assertIsNotNone(m.ready_snapshot(SimpleNamespace(command='reply'), self.path))

    def test_stale_turn_does_not_interrupt(self):
        self.args.turn = 'old'
        with self.assertRaises(m.TaskError):
            m.manage(self.args, self.path)
        self.tmux.assert_not_called()

    def test_idle_does_not_receive_escape(self):
        self.runtime.return_value = 'idle'
        self.assertEqual(m.manage(self.args, self.path)['status'], 'interrupted')
        self.tmux.assert_not_called()

    def test_manual_pane_blocks_interrupt(self):
        self.ready.side_effect = m.TaskError('manual control')
        with self.assertRaises(m.TaskError):
            m.manage(self.args, self.path)
        self.tmux.assert_not_called()

    def test_unknown_runtime_blocks_interrupt(self):
        self.runtime.return_value = 'unknown'
        with self.assertRaises(m.TaskError):
            m.manage(self.args, self.path)
        self.tmux.assert_not_called()

    def test_new_turn_clears_interruption(self):
        self.state['interruption'] = 'turn'
        m.new_turn(self.state, 'new direction', 'request')
        self.assertNotIn('interruption', self.state)

    def test_changed_turn_during_probe_blocks_interrupt(self):
        def changed(_):
            self.state['turn'] = 'manual-turn'
            m.save(self.path, self.state)
            return 'busy'
        self.runtime.side_effect = changed
        with self.assertRaises(m.TaskError):
            m.manage(self.args, self.path)
        self.tmux.assert_not_called()

    def test_old_hook_manual_prompt_is_not_treated_as_interrupted(self):
        m.manage(self.args, self.path)
        state = m.read(self.path)
        state.update(status='running', turn='manual')
        state['requests']['manual'] = {'turn': 'manual'}
        m.save(self.path, state)
        self.runtime.return_value = 'idle'
        result = m.manage(SimpleNamespace(command='status'), self.path)
        self.assertEqual(result['status'], 'running')
        self.assertNotIn('interruption', m.read(self.path))

    def test_stop_hook_after_interrupt_can_settle(self):
        m.manage(self.args, self.path)
        state = m.read(self.path)
        state.update(status='answered', turn='stop-receipt')
        m.save(self.path, state)
        self.runtime.return_value = 'idle'
        self.assertEqual(m.manage(SimpleNamespace(command='status'), self.path)['status'], 'interrupted')

    def test_interrupt_does_not_allow_finish_without_completed_answer(self):
        m.manage(self.args, self.path)
        self.runtime.return_value = 'idle'
        with self.assertRaises(m.TaskError):
            m.manage(SimpleNamespace(command='finish', turn='turn'), self.path)
        self.tmux.assert_called_once_with('send-keys', '-t', '%1', 'Escape')

    def test_runtime_failure_remains_visible_in_status(self):
        m.manage(self.args, self.path)
        self.runtime.side_effect = m.TaskError('registry unavailable')
        result = m.manage(SimpleNamespace(command='status'), self.path)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('registry unavailable', result['readiness_error'])

    def test_reply_after_interrupt_keeps_session(self):
        m.manage(self.args, self.path)
        self.runtime.return_value = 'idle'
        args = SimpleNamespace(command='reply', request_id='clarification')
        with patch.object(m, 'prompt_text', return_value='new direction'), patch.object(m, 'paste') as paste:
            result = m.manage(args, self.path)
        paste.assert_called_once_with('%1', 'new direction')
        self.assertEqual(result['session_id'], 'session')
        self.assertEqual(result['status'], 'running')
        self.assertNotIn('interruption', m.read(self.path))
