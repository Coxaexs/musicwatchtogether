"""The web player's reorder / play-next / play-now buttons in Hoffle rooms."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import huddle  # noqa: E402

GUILD = 'huddle:room-1'


class QueueActionTests(unittest.TestCase):
    def test_reorder_becomes_the_hubs_move_with_the_same_zero_based_positions(self):
        self.assertEqual(huddle.queue_action('reorder', {'from': 3, 'to': 1}, 5), {'name': 'move', 'from': 3, 'to': 1})

    def test_top_moves_the_song_to_the_front(self):
        self.assertEqual(huddle.queue_action('top', {'index': 4}, 5), {'name': 'move', 'from': 4, 'to': 0})

    def test_skipto_keeps_its_index(self):
        self.assertEqual(huddle.queue_action('skipto', {'index': 0}, 2), {'name': 'skipto', 'index': 0})

    def test_a_position_past_the_queue_is_refused_not_clamped(self):
        # The hub clamps; a stale click would otherwise move or play the wrong song.
        for name, body in (('reorder', {'from': 5, 'to': 0}), ('reorder', {'from': 0, 'to': 5}), ('top', {'index': -1}),
                           ('skipto', {'index': 5}), ('top', {}), ('reorder', {'from': 'x', 'to': 1})):
            with self.subTest(name=name, body=body):
                with self.assertRaises(ValueError):
                    huddle.queue_action(name, body, 5)


class ActionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []

        async def request(method, path, body=None):
            self.sent.append((method, path, body))
            return {}

        patches = [
            mock.patch.object(huddle, '_request', request),
            mock.patch.object(huddle, '_room_player', mock.AsyncMock(return_value={'queue': [{}, {}, {}]})),
            mock.patch.object(huddle, 'room_state', mock.AsyncMock(return_value={'ok': True})),
            mock.patch.object(huddle, 'channel_id_from', lambda guild_id: 'room-1'),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def test_reorder_reaches_the_player_route(self):
        await huddle.action(GUILD, {'action': 'reorder', 'from': 2, 'to': 0})
        self.assertEqual(self.sent, [('POST', '/api/bot/player', {
            'channelId': 'room-1', 'action': {'name': 'move', 'from': 2, 'to': 0}})])

    async def test_a_stale_position_never_reaches_the_hub(self):
        with self.assertRaises(ValueError):
            await huddle.action(GUILD, {'action': 'top', 'index': 3})
        self.assertEqual(self.sent, [])


if __name__ == '__main__':
    unittest.main()
