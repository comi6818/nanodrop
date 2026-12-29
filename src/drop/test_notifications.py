"""Exercise background consent without contacting the user's notification server."""
import asyncio
import threading
import unittest
from unittest.mock import Mock, patch

from notifications import Notifications


def job(token='one', phase='ask', **fields):
    return dict(dict(token=token, phase=phase, peer='Phone', files=['photo.jpg'], total=1024), **fields)


class Prompt:
    def __init__(self, argv, number):
        self.argv = argv
        self.stdout = asyncio.StreamReader()
        self.listening = asyncio.Event()
        self.finished = asyncio.Event()
        self.returncode = None
        self.number = number

    def publish(self):
        self.stdout.feed_data(f'{self.number}\n'.encode())

    def finish(self, output=b'', code=0):
        self.stdout.feed_data(output)
        self.stdout.feed_eof()
        self.returncode = code
        self.finished.set()

    def kill(self):
        self.finish(code=-9)

    async def wait(self):
        await self.finished.wait()
        return self.returncode

    async def communicate(self):
        self.listening.set()
        return await self.stdout.read(), None


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prompts = asyncio.Queue()
        self.results = []
        self.withdrawn = []
        self.sequence = 0
        self.delay_id = False
        launcher = patch('asyncio.create_subprocess_exec', side_effect=self.spawn)
        launcher.start()
        self.addCleanup(launcher.stop)
        self.engine = Mock()
        self.notifications = Notifications(self.engine)
        self.addAsyncCleanup(self.notifications.close)

    async def spawn(self, *args, **options):
        if '--print-id' in args:
            self.sequence += 1
            prompt = Prompt(args, self.sequence)
            if not self.delay_id:
                prompt.publish()
            self.prompts.put_nowait(prompt)
            return prompt
        if 'CloseNotification' in args:
            self.withdrawn.append(int(args[-1]))
        else:
            self.results.append(args)
        process = Prompt(args, None)
        process.finish()
        return process

    async def prompt(self):
        prompt = await asyncio.wait_for(self.prompts.get(), 1)
        await asyncio.wait_for(prompt.listening.wait(), 1)
        return prompt

    async def drain(self):
        await asyncio.wait_for(asyncio.gather(*self.notifications.tasks), 1)

    async def test_explicit_actions_with_or_without_window(self):
        main_thread = threading.get_ident()
        threads = []
        self.engine.command.side_effect = lambda cmd: threads.append(threading.get_ident())
        for action, attached in [('accept', True), ('decline', False)]:
            self.notifications.update(job(action), 'verified', attached)
            prompt = await self.prompt()
            self.assertIn('--action=accept=Accept', prompt.argv)
            self.assertIn('--action=decline=Decline', prompt.argv)
            self.assertNotIn('Unverified', prompt.argv[-1])
            prompt.finish(action.encode() + b'\n')
            await self.drain()
            self.engine.command.assert_called_once_with(dict(action=action, token=action))
            self.engine.command.reset_mock()
            self.assertNotEqual(threads[-1], main_thread)

    async def test_untrusted_text_and_duplicate_state(self):
        offer = job(peer='<b>\nA&B\u202e' + 'x' * 500, files=['<img>\0.jpg', 'other.jpg'])
        self.notifications.update(offer, 'everyone', False)
        prompt = await self.prompt()
        self.notifications.update(offer, 'everyone', True)
        body = prompt.argv[-1]
        self.assertIn('Unverified sender', body)
        self.assertIn('&lt;b&gt; A&amp;B', body)
        self.assertIn('&lt;img&gt; .jpg and 1 more', body)
        self.assertNotIn('\u202e', body)
        self.assertLess(len(body), 200)
        prompt.finish()
        await self.drain()
        self.notifications.update(offer, 'everyone', False)
        await self.drain()
        self.assertEqual(self.sequence, 1)
        self.engine.command.assert_not_called()

    async def test_dismissal_unknown_action_or_failed_command_never_decide(self):
        for token, action, status in [('one', b'', 0), ('two', b'default\n', 0), ('three', b'accept\n', 1)]:
            self.notifications.update(job(token), 'locked', False)
            prompt = await self.prompt()
            self.assertIn('Unverified', prompt.argv[-1])
            prompt.finish(action, status)
            await self.drain()
        self.engine.command.assert_not_called()

    async def test_expiry_and_desktop_acceptance_clear_pending_buttons(self):
        for phase in ('expired', 'receiving', 'cancelled'):
            self.notifications.update(job(phase), 'verified', False)
            prompt = await self.prompt()
            self.notifications.update(job(phase, phase), 'verified', True)
            await self.drain()
            self.assertLess(prompt.returncode, 0)
            self.assertIn(prompt.number, self.withdrawn)
        self.engine.command.assert_not_called()
        self.assertFalse(self.results)

    async def test_late_action_cannot_authorize_replacement(self):
        self.notifications.update(job(), 'verified', False)
        old = await self.prompt()
        old.finish(b'accept\n')
        self.notifications.update(job('two'), 'verified', False)
        new = await self.prompt()
        new.finish(b'decline\n')
        await self.drain()
        self.engine.command.assert_called_once_with(dict(action='decline', token='two'))
        self.assertCountEqual(self.withdrawn, [old.number, new.number])

    async def test_cancellation_while_id_is_in_flight(self):
        self.delay_id = True
        self.notifications.update(job(), 'everyone', False)
        prompt = await asyncio.wait_for(self.prompts.get(), 1)
        self.notifications.update(None, 'everyone', False)
        prompt.publish()
        await self.drain()
        self.assertEqual(self.withdrawn, [prompt.number])
        self.assertLess(prompt.returncode, 0)
        self.engine.command.assert_not_called()

    async def test_shutdown_stops_listener_and_retracts_request(self):
        self.notifications.update(job(), 'everyone', False)
        prompt = await self.prompt()
        await asyncio.wait_for(self.notifications.close(), 1)
        self.assertLess(prompt.returncode, 0)
        self.assertEqual(self.withdrawn, [prompt.number])
        self.engine.command.assert_not_called()

    async def test_show_only_new_detached_results(self):
        for phase in ('received', 'error'):
            visible = job(phase, phase)
            self.notifications.update(visible, 'verified', True)
            self.notifications.update(visible, 'verified', False)
            hidden = job('hidden-' + phase, phase, detail='<file> & folder')
            self.notifications.update(hidden, 'verified', False)
            self.notifications.update(hidden, 'verified', False)
        self.notifications.update(job('outbound', 'sent'), 'verified', False)
        await self.drain()
        self.assertEqual([args[-2] for args in self.results], ['Files received', 'Transfer failed'])
        for args in self.results:
            self.assertIn('&lt;file&gt; &amp; folder', args[-1])
