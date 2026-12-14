"""Language and reconnect state checks that do not require a desktop display."""
from contextlib import redirect_stderr
import io
import threading
import queue
import time
from types import SimpleNamespace
import unittest

from src.app import Application
from sound_direction.i18n import STRINGS


class InterfaceTests(unittest.TestCase):
    def test_both_languages_have_the_same_ui_keys(self):
        self.assertEqual(set(STRINGS['zh']), set(STRINGS['en']))

    def test_transcripts_change_direction_label_with_interface(self):
        application = Application.__new__(Application)
        application.transcripts = [('你好', 59.6), ('hello', None)]
        application.language = 'zh'
        application.cfg = {'direction_sector_deg': 30, 'gate_dbfs': -35,
                           'min_confidence': 0.2, 'asr_direction_min_seconds': 0.25,
                           'asr_direction_min_coverage': 0.3,
                           'asr_direction_min_consistency': 0.7,
                           'direction_unknown_log_enabled': True}
        self.assertEqual(application.transcript_lines(), ['[方向约 060° ±15°] 你好', 'hello'])
        application.language = 'en'
        self.assertEqual(application.transcript_lines(), ['[Direction ~060° ±15°] 你好', 'hello'])

    def test_asr_confirms_sentence_direction_and_rejects_unknown_direction(self):
        application = Application.__new__(Application)
        application.language = 'zh'
        application.cfg = {'direction_sector_deg': 30, 'gate_dbfs': -35,
                           'min_confidence': 0.2, 'asr_direction_min_seconds': 0.25,
                           'asr_direction_min_coverage': 0.3,
                           'asr_direction_min_consistency': 0.7}
        application.voice_direction_mode = True
        application.sentence_direction_mode = True
        application.live_direction = {'angle': 220, 'consistency': 0.9, 'valid_until': time.monotonic()+1}
        application.display_angle = 220
        application.transcripts = []
        application.asr_pending = set()
        application.asr_error = None
        application.asr_recording = False
        application.asr_message_key = 'asr_ready'
        application.asr_result_seconds = 0.0
        application.asr_label = SimpleNamespace(configure=lambda **kwargs: None)
        application.render_transcripts = lambda: None
        event = {'kind': 'result', 'sequence': 1, 'text': '你好', 'direction_deg': 68,
                 'direction_consistency': 0.8, 'recognition_seconds': 0.4, 'reason': 'silence'}
        application.asr_service = SimpleNamespace(poll=lambda: [event])
        servo_events = []
        application.servo_worker = SimpleNamespace(
            submit=lambda sequence, angle: servo_events.append((sequence, angle)))
        application.poll_asr()
        self.assertEqual(servo_events, [(1, 68)])
        self.assertEqual(application.display_angle, 68)
        self.assertEqual(application.live_direction['angle'], 68)
        self.assertAlmostEqual(application.live_direction['valid_until']-time.monotonic(), 2.0, delta=0.1)
        self.assertEqual(application.transcript_lines(), ['[方向约 060° ±15°] 你好'])
        event['sequence'] = 2
        event['direction_deg'] = None
        event.update(direction_reasons=('insufficient_coverage',), direction_seconds=0.2,
                     direction_speech_seconds=1.0, direction_coverage=0.2,
                     direction_rejected_seconds={'gate_dbfs': 0.8})
        terminal = io.StringIO()
        with redirect_stderr(terminal):
            application.poll_asr()
        self.assertEqual(application.display_angle, 68)
        self.assertEqual(application.live_direction['angle'], 68)
        self.assertEqual(application.transcript_lines(), ['[方向约 060° ±15°] 你好', '你好'])
        self.assertIn('[方向未知 #2] ASR：你好', terminal.getvalue())
        self.assertIn('方向覆盖不足', terminal.getvalue())
        application.cfg['direction_unknown_log_enabled'] = False
        event['sequence'] = 3
        terminal = io.StringIO()
        with redirect_stderr(terminal):
            application.poll_asr()
        self.assertEqual(terminal.getvalue(), '')
        application.asr_service = SimpleNamespace(poll=lambda: [{'kind': 'error', 'sequence': 3, 'message': 'model error'}])
        application.poll_asr()
        self.assertEqual(application.live_direction['angle'], 68)
        application.cfg['pointer_on_wake_only'] = True
        application.asr_service = SimpleNamespace(poll=lambda: [{
            'kind': 'result', 'sequence': 4, 'text': '普通指令', 'direction_deg': 120,
            'direction_consistency': 0.9, 'direction_speech_seconds': 1.0,
            'recognition_seconds': 0.1, 'reason': 'silence'}])
        application.poll_asr()
        self.assertEqual(application.display_angle, 68)
        self.assertEqual(servo_events, [(1, 68)])

    def test_short_empty_and_forced_segments_do_not_move_pointer(self):
        application = Application.__new__(Application)
        application.language = 'zh'
        application.cfg = {'asr_display_min_characters': 2,
                           'asr_display_min_speech_seconds': 0.45,
                           'sentence_direction_hold_seconds': 2.0}
        application.sentence_direction_mode = True
        application.live_direction = {'angle': 30, 'consistency': 0.9,
                                      'valid_until': time.monotonic()+2}
        application.display_angle = 30
        application.transcripts = []
        application.asr_pending = set()
        application.asr_error = None
        application.asr_recording = False
        application.asr_message_key = 'asr_ready'
        application.asr_result_seconds = 0.0
        application.asr_label = SimpleNamespace(configure=lambda **kwargs: None)
        application.render_transcripts = lambda: None
        application.servo_worker = None
        rejected = [
            {'sequence': 1, 'text': '嗯', 'reason': 'silence', 'direction_speech_seconds': 0.2},
            {'sequence': 2, 'text': '今天天气怎么样', 'reason': 'max_duration',
             'direction_speech_seconds': 1.0},
            {'sequence': 3, 'text': '', 'reason': 'silence', 'direction_speech_seconds': 1.0},
        ]
        for event in rejected:
            event.update(kind='result', direction_deg=120, direction_consistency=0.9,
                         recognition_seconds=0.1)
            application.asr_service = SimpleNamespace(poll=lambda event=event: [event])
            application.poll_asr()
            self.assertEqual(application.display_angle, 30)
            self.assertEqual(application.live_direction['angle'], 30)
        confirmed = {'kind': 'result', 'sequence': 4, 'text': '今天天气怎么样',
                     'reason': 'silence', 'direction_speech_seconds': 1.0,
                     'direction_deg': 240, 'direction_consistency': 0.9,
                     'recognition_seconds': 0.1}
        application.asr_service = SimpleNamespace(poll=lambda: [confirmed])
        application.poll_asr()
        self.assertEqual(application.display_angle, 240)

    def test_live_capture_waits_unless_diagnostic_mode_is_enabled(self):
        application = Application.__new__(Application)
        application.cfg = {'gate_dbfs': -35, 'hold_seconds': 0.55, 'live_direction_hold_seconds': 0.4}
        application.gate = SimpleNamespace(get=lambda: -35)
        application.tk = SimpleNamespace(TclError=Exception)
        application.queue = queue.Queue()
        application.queue.put({'_run_id': 1, 'active': True, 'angle': 220, 'speech': True,
                               'live_direction': {'angle': 210, 'consistency': 0.85,
                                                  'valid_until': time.monotonic()+1}})
        application.run_id = 1
        application.retry_pending = False
        application.voice_direction_mode = True
        application.sentence_direction_mode = True
        application.live_direction = {'angle': None, 'consistency': 0, 'valid_until': -1e9}
        application.display_angle = 0
        application.error = None
        application.done = False
        application.poll_asr = lambda: None
        application.draw = lambda now: None
        application.root = SimpleNamespace(after=lambda delay, callback: None)
        application.tick()
        self.assertEqual(application.display_angle, 0)
        self.assertFalse(application.alive)
        application.sentence_direction_mode = False
        application.queue.put({'_run_id': 1, 'active': True, 'angle': 220, 'speech': True,
                               'live_direction': {'angle': 210, 'consistency': 0.85,
                                                  'valid_until': time.monotonic()+1}})
        application.tick()
        self.assertEqual(application.display_angle, 210)
        self.assertTrue(application.alive)

    def test_clearing_text_preserves_live_pointer(self):
        application = Application.__new__(Application)
        application.transcripts = [('你好', 60)]
        application.live_direction = {'angle': 210, 'consistency': 0.85, 'valid_until': time.monotonic()+1}
        application.alive = True
        application.render_transcripts = lambda: None
        application.clear_transcripts()
        self.assertEqual(application.transcripts, [])
        self.assertEqual(application.live_direction['angle'], 210)
        self.assertTrue(application.alive)

    def test_retry_requests_old_worker_stop_before_reopening(self):
        application = Application.__new__(Application)
        application.args = SimpleNamespace(demo=False, wav=None)
        application.language = 'zh'
        application.retry_pending = False
        application.stop = threading.Event()
        application.error = 'old error'
        application.done = True
        application.asr_recording = True
        application.asr_pending = {1}
        application.asr_service = None
        application.noise_calibration_request = threading.Event()
        application.view = SimpleNamespace(notify=lambda message: None)
        application.retry_device()
        self.assertTrue(application.stop.is_set())
        self.assertTrue(application.retry_pending)
        self.assertIsNone(application.error)
        self.assertFalse(application.done)
        self.assertFalse(application.asr_recording)
        self.assertFalse(application.asr_pending)

    def test_expired_live_direction_hides_pointer(self):
        application = Application.__new__(Application)
        application.cfg = {'gate_dbfs': -35, 'live_direction_hold_seconds': 0.4}
        application.gate = SimpleNamespace(get=lambda: -35)
        application.tk = SimpleNamespace(TclError=Exception)
        application.queue = queue.Queue()
        application.run_id = 1
        application.retry_pending = False
        application.voice_direction_mode = True
        application.sentence_direction_mode = True
        application.live_direction = {'angle': 60, 'consistency': 0.8,
                                      'valid_until': time.monotonic()-0.1}
        application.error = None
        application.done = False
        application.last_result = time.monotonic()
        application.poll_asr = lambda: None
        application.draw = lambda now: None
        application.root = SimpleNamespace(after=lambda delay, callback: None)
        application.tick()
        self.assertFalse(application.alive)

    def test_demo_without_vad_keeps_short_hold(self):
        application = Application.__new__(Application)
        application.cfg = {'hold_seconds': 0.55, 'vad_enabled': False}
        application.error = None
        application.done = False
        application.last_result = 10.0
        application.tracker = SimpleNamespace(last_active=10.0)
        application.latest = {'speech': None, 'active': False, 'angle': 60}
        self.assertTrue(application.direction_visible(10.1))
        self.assertFalse(application.direction_visible(10.6))


if __name__ == '__main__':
    unittest.main()
