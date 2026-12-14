"""基于 ODAS/KWS 事件复用原声源界面的应用。"""
import json
import queue
import time

from companion.interaction import DirectionalInteraction
from companion.kws import MultiChannelKws
from companion.odas import OdasService
from sound_direction.asr import Utterance
from src.app import Application


class CompanionApplication(Application):
    def __init__(self, tk, cfg, args):
        cfg = dict(cfg)
        cfg['pointer_on_wake_only'] = True
        self.wake_events = queue.Queue(maxsize=8)
        self.wake_sequence = 0
        self.audio_jobs = None
        self.dropped_frames = 0
        self.odas_service = None
        super().__init__(tk, cfg, args)

    def _enqueue_audio(self, frames, tracks, direction):
        if self.audio_jobs is None:
            return
        item = (frames, tracks, direction)
        while True:
            try:
                self.audio_jobs.put_nowait(item)
                break
            except queue.Full:
                try:
                    self.audio_jobs.get_nowait()
                    self.dropped_frames += 1
                except queue.Empty:
                    pass
        self.put({
            'dbfs': direction['dbfs'], 'rms': direction['rms'],
            'confidence': direction['confidence'], 'active': False, 'angle': None,
            'speech': any(track['activity'] >= 0.3 for track in tracks),
            'effective_gate_dbfs': self.cfg['gate_dbfs'],
        }, self.run_id)

    def _odas_error(self, exc):
        self.put({'error': str(exc)}, self.run_id)

    def _submit_command(self, event):
        if self.asr_service is None:
            return
        samples = event['samples']
        audio_seconds = len(samples)/event['sample_rate']
        self.asr_service.submit(Utterance(
            samples=samples, sample_rate=event['sample_rate'], reason=event['reason'],
            direction_deg=event['angle'], direction_consistency=event.get('consistency', 1.0),
            direction_seconds=audio_seconds if event['angle'] is not None else 0,
            direction_speech_seconds=audio_seconds,
            direction_coverage=float(event['angle'] is not None)))

    def work(self, run_id, stop):
        try:
            self.audio_jobs = queue.Queue(maxsize=20)
            interaction = DirectionalInteraction(self.cfg, kws=MultiChannelKws(self.cfg))
            self.odas_service = OdasService(
                self.cfg, self._enqueue_audio, self._odas_error, self.args.wav)
            self.odas_service.start()
            while not stop.is_set():
                try:
                    frames, tracks, direction = self.audio_jobs.get(timeout=0.1)
                except queue.Empty:
                    continue
                for event in interaction.process(frames, tracks, direction):
                    if event['type'] == 'wake':
                        self.wake_sequence += 1
                        event['wake_sequence'] = self.wake_sequence
                        try:
                            self.wake_events.put_nowait(event)
                        except queue.Full:
                            self.wake_events.get_nowait()
                            self.wake_events.put_nowait(event)
                        self.asr_recording = True
                    elif event['type'] == 'command':
                        self.asr_recording = False
                        print(json.dumps({
                            'type': 'command', 'reason': event['reason'],
                            'angle': event['angle'], 'track_id': event['track_id'],
                            'audio_seconds': len(event['samples'])/event['sample_rate'],
                            'state': event['state'],
                        }, ensure_ascii=False), flush=True)
                        if len(event['samples']):
                            self._submit_command(event)
            if not stop.is_set():
                self.put({'done': True}, run_id)
        except Exception as exc:
            if not stop.is_set():
                self.put({'error': str(exc)}, run_id)
        finally:
            self.asr_recording = False
            if self.odas_service is not None:
                self.odas_service.close()

    def tick(self):
        while True:
            try:
                event = self.wake_events.get_nowait()
            except queue.Empty:
                break
            hold = self.cfg.get('interaction', {}).get(
                'pointer_hold_seconds', self.cfg.get('sentence_direction_hold_seconds', 2.0))
            self.live_direction = {
                'angle': event['angle'], 'consistency': event.get('consistency', 1.0),
                'valid_until': time.monotonic()+hold,
                'wake_uncertain': event['angle'] is None,
            }
            if event['angle'] is not None:
                self.display_angle = event['angle']
            self.asr_message_key = 'wake_detected'
            print(json.dumps({
                'type': 'wake', 'sequence': event['wake_sequence'],
                'angle': event['angle'], 'track_id': event['track_id'],
                'kws_source': event.get('kws_source'),
                'direction_quality': event.get('direction_quality'),
                'dropped_frames': getattr(self, 'dropped_frames', 0),
                'kws_track_angle': event.get('kws_track_angle'),
                'consistency': self.live_direction['consistency'],
                'keyword': event['keyword'], 'state': event['state'],
            }, ensure_ascii=False), flush=True)
            if event['angle'] is not None and self.servo_worker is not None:
                self.servo_worker.submit(event['wake_sequence'], event['angle'])
        super().tick()
