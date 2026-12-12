"""验证 Canvas 截止消息，只用模拟的 Canvas 响应和 QQ 回执。"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from plugins import canvas


class Clock(datetime):
    current = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.current.astimezone().replace(tzinfo=None)
        return cls.current.astimezone(tz)


class CanvasNotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).parent)))
        self.state_path = folder / 'canvas-state.json'
        config_path = folder / 'canvas.json'
        canvas._save_json(config_path, {
            'token': 'test-fixture',
            'watch': {'announcements': False, 'modules': False, 'grades': False},
        })
        self.enterContext(patch.multiple(canvas, datetime=Clock, STATE_PATH=self.state_path,
                                         CONFIG_PATH=config_path, SLEEP_BETWEEN_MSGS=0,
                                         DAILY_SUMMARY_HOUR=-1))
        Clock.current = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
        self.plugin = self.make_plugin()
        self.names = {1: '课程 A'}
        self.seen = {'asg:9'}

    def make_plugin(self):
        plugin = canvas.CanvasPlugin()
        plugin.cfg = SimpleNamespace(OWNER_QQ='12345')
        plugin.client = SimpleNamespace(send_private_confirmed=AsyncMock(return_value=True))
        plugin.db = Mock()
        return plugin

    @staticmethod
    def assignment(due, *, assignment_id=9, name='大作业', submission=None):
        return {
            'id': assignment_id, '_course': 1, 'name': name,
            'due_at': due.isoformat() if due else None, 'submission': submission,
        }

    def state_on_disk(self):
        return canvas._load_json(self.state_path, {})

    @staticmethod
    def sent_messages(plugin):
        return [call.args[1] for call in plugin.client.send_private_confirmed.await_args_list]

    async def test_seed_full_poll_and_retry_earlier_due(self):
        old = Clock.current + timedelta(days=5)
        new = Clock.current + timedelta(days=2)
        current = self.assignment(old)

        async def fetch(session, base, path, params=None):
            if path.endswith('/users/self'):
                return [{'name': '同学'}], None
            if path.endswith('/courses'):
                return [{'id': 1, 'name': '课程 A'}], None
            if path.endswith('/assignments'):
                return ([dict(current)], None) if current else ([], 'network(Fixture)')
            self.fail(f'unexpected endpoint {path}')

        self.plugin._get = fetch
        await self.plugin._check_inner()
        self.assertEqual(len(self.sent_messages(self.plugin)), 1)
        self.assertIn('首次运行', self.sent_messages(self.plugin)[0])
        self.assertEqual(canvas._parse_iso(self.state_on_disk()['deadlines']['1_9']['due']), old)

        current = None
        await self.plugin._check_inner()
        self.assertEqual(canvas._parse_iso(self.state_on_disk()['deadlines']['1_9']['due']), old)
        current = self.assignment(new)
        self.plugin.client.send_private_confirmed.return_value = False
        await self.plugin._check_inner()
        self.assertEqual(canvas._parse_iso(self.state_on_disk()['deadlines']['1_9']['due']), old)
        self.plugin.client.send_private_confirmed.return_value = True
        await self.plugin._check_inner()
        await self.plugin._check_inner()
        self.assertEqual(len(self.sent_messages(self.plugin)), 3)
        self.assertIn('截止时间变更', self.sent_messages(self.plugin)[-1])
        self.assertEqual(canvas._parse_iso(self.state_on_disk()['deadlines']['1_9']['due']), new)

    async def test_legacy_flags_reset_and_reminders_follow_new_due_after_restart(self):
        old = Clock.current + timedelta(hours=1)
        new = Clock.current + timedelta(hours=48)
        state = {'deadlines': {'1_9': {'due': old.isoformat(), 'w24': True, 'w2': True}}}
        changed = self.assignment(new)
        await self.plugin._check_deadlines(self.names, [changed], state, self.seen)
        self.assertIn('截止时间变更', self.sent_messages(self.plugin)[0])
        self.assertNotIn('w24', self.state_on_disk()['deadlines']['1_9'])
        self.assertNotIn('w2', self.state_on_disk()['deadlines']['1_9'])

        restarted = self.make_plugin()
        equivalent = self.assignment(new.astimezone(timezone(timedelta(hours=8))))
        await restarted._check_deadlines(self.names, [equivalent], self.state_on_disk(), self.seen)
        self.assertEqual(self.sent_messages(restarted), [])
        Clock.current += timedelta(hours=25)
        await restarted._check_deadlines(self.names, [changed], self.state_on_disk(), self.seen)
        self.assertIn('24 小时', self.sent_messages(restarted)[0])
        Clock.current += timedelta(hours=22)
        await restarted._check_deadlines(self.names, [changed], self.state_on_disk(), self.seen)
        self.assertIn('2 小时', self.sent_messages(restarted)[1])
        await restarted._check_deadlines(self.names, [changed], self.state_on_disk(), self.seen)
        self.assertEqual(len(self.sent_messages(restarted)), 2)

    async def test_change_inside_window_only_sends_one_notice(self):
        old = Clock.current + timedelta(hours=40)
        new = Clock.current + timedelta(hours=1)
        state = {'deadlines': {'1_9': {'due': old.isoformat()}}}
        await self.plugin._check_deadlines(self.names, [self.assignment(new)], state, self.seen)
        await self.plugin._check_deadlines(self.names, [self.assignment(new)], state, self.seen)
        self.assertEqual(len(self.sent_messages(self.plugin)), 1)
        self.assertIn('截止时间变更', self.sent_messages(self.plugin)[0])
        self.assertTrue(state['deadlines']['1_9']['w24'] and state['deadlines']['1_9']['w2'])

        half = self.assignment(new)
        del half['due_at']
        await self.plugin._check_deadlines(self.names, [half], state, self.seen)
        self.assertEqual(len(self.sent_messages(self.plugin)), 1)
        await self.plugin._check_deadlines(self.names, [self.assignment(None)], state, self.seen)
        self.assertIn('新截止:已取消', self.sent_messages(self.plugin)[-1])
        await self.plugin._check_deadlines(self.names, [self.assignment(None)], state, self.seen)
        self.assertEqual(len(self.sent_messages(self.plugin)), 2)

    async def test_completed_stops_all_reminders_but_reassignment_reopens(self):
        local = Clock.current.astimezone().replace(hour=22, minute=0)
        Clock.current = local
        due = local + timedelta(hours=3)
        states = [
            {'workflow_state': 'submitted'}, {'workflow_state': 'graded'},
            {'workflow_state': 'pending_review'}, {'excused': True},
            {'submitted_at': Clock.current.isoformat()},
        ]
        completed = [self.assignment(due, assignment_id=i, name=f'已办-{i}', submission=sub)
                     for i, sub in enumerate(states, start=1)]
        redo = self.assignment(due, name='需重交', submission={
            'workflow_state': 'graded', 'redo_request': True,
        })
        all_assignments = completed + [redo]
        state = {}
        with patch.object(canvas, 'DAILY_SUMMARY_HOUR', 22):
            await self.plugin._check_deadlines(self.names, all_assignments, state, self.seen)
            await self.plugin._maybe_daily_summary(self.names, all_assignments, state)
        messages = self.sent_messages(self.plugin)
        self.assertEqual(len(messages), 2)
        self.assertTrue(all('需重交' in txt and '已办' not in txt for txt in messages))
        self.assertEqual([d.title for d in self.plugin._deadline_items(self.names, all_assignments)],
                         ['需重交'])
        digest = self.plugin._render_digest({}, self.names, [], all_assignments)
        self.assertIn('需重交', digest)
        self.assertNotIn('已办', digest)


if __name__ == '__main__':
    unittest.main()
