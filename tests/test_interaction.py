import sys
import types
import unittest
from unittest import mock

import numpy as np

from companion.interaction import DirectionalInteraction, wake_direction


RATE = 16000
FRAME = 512
WAKE_VALUE = 30000


class FakeKWS:
    def __init__(self):
        self.calls = []
        self.channel_count = None
        self.reset_count = 0

    def create_channels(self, count=4):
        self.channel_count = count

    def process(self, channel, pcm_int16, speech_bool):
        pcm = pcm_int16.copy()
        self.calls.append((channel, pcm, speech_bool))
        if np.any(pcm == WAKE_VALUE):
            return '小丽小丽'
        return None

    def process_raw(self, pcm):
        return '小丽小丽' if np.any(pcm == WAKE_VALUE) else None

    def reset(self):
        self.reset_count += 1


class FakeVAD:
    def __init__(self, cfg):
        self.cfg = cfg
        self.speech = False
        self.inputs = []

    def process(self, pcm):
        self.inputs.append(pcm.copy())
        speech = self.speech(pcm) if callable(self.speech) else self.speech
        return {'speech': bool(speech)}


class FakeVADFactory:
    def __init__(self):
        self.created = []

    def __call__(self, cfg):
        vad = FakeVAD(cfg)
        self.created.append(vad)
        return vad


def track(slot, angle, activity=1.0, track_id=None):
    return {
        'slot': slot,
        'id': track_id or 'track-'+str(slot),
        'angle': angle,
        'activity': activity,
    }


def audio(values):
    return np.tile(np.asarray(values, dtype=np.int16), (FRAME, 1))


class InteractionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            'rate': RATE,
            'frame_size': FRAME,
            'interaction': {
                'preroll_seconds': 1.0,
                'sector_half_width_deg': 20,
                'command_silence_seconds': 0.7,
                'command_timeout_seconds': 8,
            },
        }
        self.kws = FakeKWS()
        self.vad_factory = FakeVADFactory()
        self.interaction = DirectionalInteraction(
            self.cfg, kws=self.kws, vad_factory=self.vad_factory)

    def wake(self, slot=0, angle=0, track_id='wake-source'):
        self.interaction.vads[slot].speech = True
        frames = audio([11, 22, 33, 44])
        frames[:, slot] = WAKE_VALUE
        events = self.interaction.process(
            frames, [track(slot, angle, track_id=track_id)])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['type'], 'wake')
        return events[0]

    def finish_with_silence(self):
        self.interaction.command_vad.speech = False
        for _ in range(21):
            self.assertEqual(self.interaction.process(audio([0, 0, 0, 0]), []), [])
        events = self.interaction.process(audio([0, 0, 0, 0]), [])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['reason'], 'silence')
        return events[0]

    def test_wake_uses_raw_array_across_zero_not_leaking_kws_slot(self):
        self.cfg.update(gate_dbfs=-40, min_confidence=0.2)
        tracks = [track(0, 131), track(1, 2)]
        for angle in [359, 1]*6 + [150, 230]:
            self.interaction.process(audio([1, 2, 0, 0]), tracks,
                                     dict(angle=angle, dbfs=-30, confidence=0.8))
        self.interaction.vads[0].speech = True
        wake, = self.interaction.process(audio([WAKE_VALUE, 2, 0, 0]), tracks,
                                         dict(angle=275, dbfs=-60, confidence=0.8))
        self.assertLess(min(wake['angle'], 360-wake['angle']), 0.01)
        self.assertEqual(wake['slot'], 1)
        self.assertEqual(wake['kws_track_angle'], 131)
        self.assertEqual(wake['track_id'], 'track-1')
        command = self.finish_with_silence()
        self.assertEqual(command['angle'], wake['angle'])
        self.assertFalse(self.interaction._directions)

    def test_ambiguous_directions_do_not_steer(self):
        self.cfg.update(gate_dbfs=-40, min_confidence=0.2)
        tracks = [track(0, 80)]
        for angle in [0, 180]*9:
            self.interaction.process(audio([1, 0, 0, 0]), tracks,
                                     dict(angle=angle, dbfs=-30, confidence=0.8))
        self.interaction.vads[0].speech = True
        wake, = self.interaction.process(audio([WAKE_VALUE, 0, 0, 0]), tracks,
                                         dict(angle=None, dbfs=-60, confidence=0.0))
        self.assertIsNone(wake['angle'])
        self.assertIsNone(self.finish_with_silence()['angle'])

    def raw_frame(self, angle, hit=False, db=-46):
        pcm = np.full(FRAME, WAKE_VALUE if hit else 1, dtype=np.int16)
        return self.interaction.process(audio([0]*4), [], dict(
            angle=angle, dbfs=db, confidence=0.8, wake_pcm=pcm))

    def test_quiet_raw_wake_without_odas_track_and_rewake_during_command(self):
        for _ in range(5):
            self.raw_frame(355)
        first, = self.raw_frame(355, True)
        self.assertEqual(first['kws_source'], 'raw')
        self.assertAlmostEqual(first['angle'], 355)
        self.interaction.command_vad.speech = True
        self.assertEqual(self.raw_frame(355, True), [])  # 同一句不重复触发
        for _ in range(32):
            self.raw_frame(60)
        end, second = self.raw_frame(60, True)
        self.assertEqual(end['reason'], 'rewake')
        self.assertAlmostEqual(end['angle'], 355)
        self.assertAlmostEqual(second['angle'], 60)
        self.assertEqual(self.interaction.state, 'LISTENING')

    def test_raw_direction_survives_command_endpoint(self):
        self.wake(slot=1, angle=120)
        for _ in range(21):
            self.raw_frame(35)
        end, = self.raw_frame(35)
        self.assertEqual(end['type'], 'command')
        for _ in range(3):
            self.raw_frame(None, db=-75)
        second, = self.raw_frame(None, True, db=-75)
        self.assertAlmostEqual(second['angle'], 35)

    def test_short_consistent_wake_survives_noise_and_loud_transient(self):
        history = [(a, 0.5, -50) for a in range(0, 360, 12)]
        history += [(a, 0.9, -37) for a in [359, 1, 0, 2, 358]]+[(160, 0.9, -8)]
        angle, quality = wake_direction(history, self.cfg)
        self.assertLess(min(angle, 360-angle), 2)
        self.assertGreater(quality, 0.5)

    def test_insufficient_or_dispersed_direction_is_not_guessed(self):
        for history in [[(30, 1, -32)]*3, [(30, 1, -60)]*30,
                        [(a, 0.8, -34) for a in range(0, 360, 10)],
                        [(0, 0.8, -32)]*12 + [(100, 0.8, -32)]*10]:
            self.assertIsNone(wake_direction(history, self.cfg)[0])

    def test_non_speech_does_not_call_kws(self):
        events = self.interaction.process(audio([1, 2, 3, 4]), [track(0, 10)])
        self.assertEqual(events, [])
        self.assertEqual(self.kws.calls, [])
        self.assertEqual(self.kws.channel_count, 4)
        expected_cfg = {
            'rate': RATE,
            'frame_size': FRAME,
            'vad_mode': 2,
            'vad_channel': 0,
        }
        self.assertEqual([vad.cfg for vad in self.vad_factory.created], [expected_cfg]*5)
        for slot, vad in enumerate(self.interaction.vads):
            self.assertEqual(vad.inputs[0].shape, (FRAME, 1))
            np.testing.assert_array_equal(vad.inputs[0][:, 0], np.full(FRAME, slot+1))
        self.assertEqual(self.interaction.command_vad.inputs, [])

    def test_default_kws_is_created_lazily(self):
        vad_factory = FakeVADFactory()
        interaction = DirectionalInteraction(self.cfg, vad_factory=vad_factory)
        module = types.ModuleType('companion.kws')
        created = []

        def create_kws(cfg):
            engine = FakeKWS()
            created.append((cfg, engine))
            return engine

        module.MultiChannelKws = create_kws
        with mock.patch.dict(sys.modules, {'companion.kws': module}):
            interaction.process(audio([1, 2, 3, 4]), [track(0, 10)])
            self.assertEqual(created, [])
            interaction.vads[0].speech = True
            interaction.process(audio([1, 2, 3, 4]), [track(0, 10)])
            self.assertEqual(len(created), 1)
            interaction.process(audio([1, 2, 3, 4]), [track(0, 10)])
            self.assertEqual(len(created), 1)
        self.assertIs(created[0][0], self.cfg)
        self.assertEqual(created[0][1].channel_count, 4)

    def test_wraparound_sector_selects_highest_activity_and_rejects_outside(self):
        wake = self.wake(slot=1, angle=350)
        self.assertEqual(wake, {
            'type': 'wake',
            'angle': 350,
            'track_id': 'wake-source',
            'slot': 1,
            'keyword': '小丽小丽',
            'state': 'LISTENING',
        })
        self.interaction.command_vad.speech = True
        tracks = [
            track(0, 348, activity=0.2, track_id='low'),
            track(2, 8, activity=0.9, track_id='inside'),
            track(3, 30, activity=1.0, track_id='outside'),
        ]
        self.assertEqual(self.interaction.process(audio([101, 102, 203, 304]), tracks), [])
        command = self.finish_with_silence()
        np.testing.assert_array_equal(command['samples'][FRAME:2*FRAME], np.full(FRAME, 203))
        self.assertFalse(np.any(command['samples'] == 304))
        self.assertEqual(command['angle'], 350)
        self.assertEqual(command['track_id'], 'inside')

    def test_slot_switch_still_follows_physical_sector(self):
        self.wake(slot=0, angle=100)
        self.interaction.command_vad.speech = True
        tracks = [
            track(0, 240, activity=10, track_id='old-slot-outside'),
            track(1, 110, activity=0.5, track_id='lower-activity'),
            track(2, 95, activity=0.8, track_id='new-slot'),
        ]
        self.interaction.process(audio([11, 22, 333, 44]), tracks)
        command = self.finish_with_silence()
        np.testing.assert_array_equal(command['samples'][FRAME:2*FRAME], np.full(FRAME, 333))
        self.assertEqual(command['track_id'], 'new-slot')

    def test_no_sector_candidate_uses_silence(self):
        self.wake(slot=0, angle=60)
        self.interaction.command_vad.speech = True
        self.interaction.process(
            audio([10, 20, 777, 40]),
            [track(2, 100, activity=99, track_id='outside')],
        )
        command = self.finish_with_silence()
        np.testing.assert_array_equal(command['samples'][FRAME:2*FRAME], np.zeros(FRAME))
        self.assertFalse(np.any(command['samples'] == 777))
        self.assertEqual(command['track_id'], 'wake-source')

    def test_pre_rolls_keep_continuous_wake_and_command_audio(self):
        history = []
        for value in range(1, 41):
            frames = audio([value, 0, 0, 0])
            history.append(frames[:, 0].copy())
            self.assertEqual(self.interaction.process(frames, [track(0, 20)]), [])

        wake_frames = audio([0, 0, 0, 0])
        wake_frames[:, 0] = WAKE_VALUE
        self.interaction.vads[0].speech = True
        events = self.interaction.process(wake_frames, [track(0, 20)])
        self.assertEqual(events[0]['type'], 'wake')
        self.assertEqual(len(self.kws.calls), 2)
        expected_kws_pre_roll = np.concatenate(history)[-RATE//2:]
        np.testing.assert_array_equal(self.kws.calls[0][1], expected_kws_pre_roll)
        np.testing.assert_array_equal(self.kws.calls[1][1], wake_frames[:, 0])
        self.assertTrue(all(call[0] == 0 and call[2] for call in self.kws.calls))

        expected_command_pre_roll = np.concatenate(history+[wake_frames[:, 0]])[-RATE:]
        command_frames = audio([1234, 0, 0, 0])
        self.interaction.command_vad.speech = True
        self.interaction.process(command_frames, [track(0, 20)])
        command = self.finish_with_silence()
        expected = np.concatenate((
            expected_command_pre_roll,
            command_frames[:, 0],
            np.zeros(22*FRAME, dtype=np.int16),
        ))
        np.testing.assert_array_equal(command['samples'], expected)
        self.assertEqual(command['sample_rate'], RATE)
        self.assertEqual(command['reason'], 'silence')
        self.assertEqual(command['state'], 'STANDBY')
        self.assertEqual(self.interaction.state, 'STANDBY')
        self.assertEqual(self.kws.reset_count, 1)

    def test_timeout_returns_to_standby_and_resets_kws(self):
        self.wake(slot=3, angle=270)
        self.interaction.command_vad.speech = True
        for index in range(250):
            events = self.interaction.process(audio([0, 0, 0, 0]), [])
            if index < 249:
                self.assertEqual(events, [])
        self.assertEqual(len(events), 1)
        command = events[0]
        self.assertEqual(command['type'], 'command')
        self.assertEqual(command['reason'], 'timeout')
        self.assertEqual(command['angle'], 270)
        self.assertEqual(command['track_id'], 'wake-source')
        self.assertEqual(command['state'], 'STANDBY')
        self.assertEqual(len(command['samples']), FRAME+8*RATE)
        self.assertEqual(command['samples'].dtype, np.dtype(np.int16))
        self.assertEqual(self.interaction.state, 'STANDBY')
        self.assertEqual(self.kws.reset_count, 1)


if __name__ == '__main__':
    unittest.main()
