import queue
from types import SimpleNamespace
import unittest
from unittest import mock

import numpy as np

from src.companion_app import CompanionApplication


class CompanionApplicationTests(unittest.TestCase):
    def test_wake_event_alone_moves_pointer_and_servo(self):
        application = CompanionApplication.__new__(CompanionApplication)
        application.wake_events = queue.Queue()
        application.wake_events.put({'wake_sequence': 3, 'angle': 350, 'track_id': 9,
                                     'keyword': '小丽小丽', 'state': 'LISTENING'})
        application.cfg = {'sentence_direction_hold_seconds': 2.0}
        application.live_direction = None
        application.display_angle = None
        application.asr_message_key = None
        servo_events = []
        application.servo_worker = SimpleNamespace(
            submit=lambda sequence, angle: servo_events.append((sequence, angle)))
        with mock.patch('src.app.Application.tick', lambda self: None):
            application.tick()
        self.assertEqual(application.display_angle, 350)
        self.assertEqual(application.live_direction['angle'], 350)
        self.assertEqual(application.asr_message_key, 'wake_detected')
        self.assertEqual(servo_events, [(3, 350)])
        application.wake_events.put({'wake_sequence': 4, 'angle': None, 'track_id': 9,
                                     'keyword': '小丽小丽', 'state': 'LISTENING',
                                     'consistency': 0.0})
        with mock.patch('src.app.Application.tick', lambda self: None):
            application.tick()
        self.assertIsNone(application.live_direction['angle'])
        self.assertEqual(servo_events, [(3, 350)])

    def test_command_uses_locked_direction_for_downstream_asr(self):
        application = CompanionApplication.__new__(CompanionApplication)
        submitted = []
        application.asr_service = SimpleNamespace(submit=submitted.append)
        samples = np.arange(32, dtype=np.int16)
        application._submit_command({
            'samples': samples, 'sample_rate': 16000, 'reason': 'silence',
            'angle': 350, 'track_id': 9,
        })
        utterance = submitted[0]
        np.testing.assert_array_equal(utterance.samples, samples)
        self.assertEqual(utterance.direction_deg, 350)
        self.assertEqual(utterance.direction_coverage, 1.0)
        self.assertEqual(utterance.reason, 'silence')


if __name__ == '__main__':
    unittest.main()
