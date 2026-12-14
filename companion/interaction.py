"""唤醒词与物理声源扇区驱动的交互状态机。"""
from collections import deque
import math

import numpy as np

from sound_direction.speech import SpeechDetector
from .servo import wrap180


def wake_direction(history, cfg, diagnostic=None):
    """从关键词窗口提取占优方向。全局显示门限不应截掉较轻的唤醒词。"""
    settings = cfg.get('interaction', {})
    seconds = settings.get('wake_min_seconds', 0.128)
    minimum = max(3, math.ceil(seconds*cfg.get('rate', 16000)/cfg.get('frame_size', 512)))
    valid = [(a, c, db) for a, c, db in history
             if a is not None and c > 0 and c >= cfg.get('min_confidence', 0.2)
             and db >= settings.get('wake_floor_dbfs', -55)]
    info = diagnostic if diagnostic is not None else {}
    info.update(frames=len(valid), reason='too_few_frames')
    if len(valid) < minimum:
        return None, 0.0

    angles, confidence, db = np.asarray(valid).T
    # 用语音强帧做相对基准，限制单个瞬态噪声的影响。
    reference = np.percentile(db, 85)
    weights = confidence**2 * np.minimum(10**((db-reference)/16), 1.5)
    strong = db >= reference-12
    weights[~strong] = 0
    distances = abs((angles[:, None]-angles+180) % 360-180)
    groups = (distances <= 30) & strong
    scores = groups @ weights
    best = int(np.argmax(scores))
    dominant = groups[best]
    share = scores[best]/weights.sum()
    # 只把与主峰不重叠的方向当作竞争者，零度两侧属于同一方向。
    second = scores[distances[best] > 60].max(initial=0)
    ratio = second/scores[best]
    info.update(strong=int(strong.sum()), support=int(dominant.sum()),
                reference_dbfs=round(float(reference), 1), share=round(float(share), 3),
                runner_up=round(float(ratio), 3))
    if dominant.sum() < minimum:
        return None, 0.0
    if share < 0.42 or ratio > 0.72:
        info['reason'] = 'competing_directions'
        return None, 0.0
    mean = np.average(np.exp(1j*np.deg2rad(angles[dominant])), weights=weights[dominant])
    info['reason'] = 'stable'
    return float(np.angle(mean, deg=True)) % 360, float(abs(mean)*share)


class DirectionalInteraction:
    CHANNELS = 4
    WAKE_WORD = '小丽小丽'

    def __init__(self, cfg, kws=None, vad_factory=SpeechDetector):
        self.cfg = cfg
        self.kws = kws
        self.rate = int(cfg.get('rate', 16000))
        self.frame_size = int(cfg.get('frame_size', 512))
        interaction = cfg.get('interaction', {})
        self._directions = deque(maxlen=math.ceil(
            interaction.get('wake_window_seconds', 1.25)*self.rate/self.frame_size))
        self._raw_history = self._empty_audio()
        self._cooldown = 0
        self._cooldown_samples = int(interaction.get('wake_cooldown_seconds', 0.8)*self.rate)
        self._consistency = 0.0
        self._wake_pre_roll_samples = self.rate//2
        self._command_pre_roll_samples = int(interaction.get('preroll_seconds', 1.0)*self.rate)
        self._sector_deg = float(interaction.get('sector_half_width_deg', 20))
        self._silence_limit = int(interaction.get('command_silence_seconds', 0.7)*self.rate)
        self._max_command_samples = int(interaction.get('command_timeout_seconds', 8)*self.rate)
        self.state = 'STANDBY'
        self._vad_factory = vad_factory
        self._vad_config = {
            'rate': self.rate,
            'frame_size': self.frame_size,
            'vad_mode': 2,
            'vad_channel': 0,
        }
        if self.kws is not None:
            create_channels = getattr(self.kws, 'create_channels', None)
            if create_channels is not None:
                create_channels(count=self.CHANNELS)
        self.vads = [self._make_vad() for _ in range(self.CHANNELS)]
        self.command_vad = self._make_vad()
        self._history = [self._empty_audio() for _ in range(self.CHANNELS)]
        self._speech = [False]*self.CHANNELS
        self._angle = None
        self._track_id = None
        self._command_chunks = []
        self._command_elapsed = 0
        self._silence_samples = 0

    @staticmethod
    def _empty_audio():
        return np.zeros(0, dtype=np.int16)

    def _make_vad(self):
        return self._vad_factory(dict(self._vad_config))

    def _get_kws(self):
        if self.kws is None:
            # 默认模型只在首个语音帧需要识别时加载。
            from .kws import MultiChannelKws
            self.kws = MultiChannelKws(self.cfg)
            create_channels = getattr(self.kws, 'create_channels', None)
            if create_channels is not None:
                create_channels(count=self.CHANNELS)
        return self.kws

    @staticmethod
    def _speech_result(result):
        return bool(result['speech'] if isinstance(result, dict) else result)

    def process(self, frames, tracks, direction=None):
        """处理一组四路分离 PCM，并返回本次产生的事件。"""
        frames = np.asarray(frames, dtype=np.int16)
        if frames.ndim != 2 or frames.shape[1] != self.CHANNELS:
            raise ValueError('frames must have shape (N, 4)')
        self._cooldown = max(0, self._cooldown-len(frames))
        raw = None if direction is None else direction.get('wake_pcm')
        if direction is not None and (raw is not None or self.state == 'STANDBY'):
            self._directions.append((direction['angle'], direction['confidence'], direction['dbfs']))
        if raw is not None:
            # 独立的原麦流不受分离轨迹丢失、VAD 截断或上一条命令的影响。
            self._raw_history = np.concatenate((self._raw_history, raw))[-self._command_pre_roll_samples:]
            keyword = self._get_kws().process_raw(raw)
            if keyword and not self._cooldown:
                events = []
                if self.state == 'LISTENING':
                    events.append(self._finish_command('rewake'))
                events.append(self._start_listening(None, None, keyword, tracks))
                return events
        if self.state == 'STANDBY':
            return self._process_standby(frames, tracks)
        return self._process_listening(frames, tracks, raw)

    def _process_standby(self, frames, tracks):
        # 预卷不含当前帧；历史先纳入当前帧，供命中后的指令预卷使用。
        pre_rolls = [item[-self._wake_pre_roll_samples:].copy() for item in self._history]
        previous_speech = self._speech
        current_speech = []
        for slot in range(self.CHANNELS):
            pcm = frames[:, slot].copy()
            self._history[slot] = np.concatenate((self._history[slot], pcm))[-self._command_pre_roll_samples:]
            mono = np.ascontiguousarray(frames[:, slot:slot+1])
            current_speech.append(self._speech_result(self.vads[slot].process(mono)))
        self._speech = current_speech

        for slot, speech in enumerate(current_speech):
            if not speech:
                continue
            payloads = []
            if not previous_speech[slot] and len(pre_rolls[slot]):
                payloads.append(pre_rolls[slot])
            payloads.append(frames[:, slot])
            for pcm in payloads:
                keyword = self._get_kws().process(slot, np.ascontiguousarray(pcm), True)
                if keyword is None or self._cooldown:
                    continue
                track = self._track_for_slot(tracks, slot)
                if track is not None:
                    return [self._start_listening(slot, track, keyword, tracks)]
        return []

    @staticmethod
    def _track_for_slot(tracks, slot):
        for track in tracks:
            if int(track['slot']) == slot:
                return track
        return None

    def _start_listening(self, slot, track, keyword, tracks):
        self.state = 'LISTENING'
        self._cooldown = self._cooldown_samples
        from_raw = track is None
        self._angle = None if from_raw else float(track['angle']) % 360
        self._consistency = 1.0
        diagnostic = {}
        if self._directions:
            quality = {}
            self._angle, self._consistency = wake_direction(self._directions, self.cfg, quality)
            diagnostic = {'kws_track_angle': None if from_raw else track['angle'],
                          'consistency': self._consistency, 'direction_quality': quality,
                          'kws_source': 'raw' if from_raw else 'separated'}
            if self._angle is not None and tracks:
                closest = min(tracks, key=lambda t: abs(wrap180(t['angle']-self._angle)))
                if abs(wrap180(closest['angle']-self._angle)) <= self._sector_deg:
                    track = closest
                    slot = int(track['slot'])
        self._track_id = None if track is None else track['id']
        self._directions.clear()
        # 直接唤醒可能发生在收指令期间，这时只有原麦预卷是连续的。
        self._command_chunks = [(self._raw_history if from_raw else self._history[slot]).copy()]
        self._command_elapsed = 0
        self._silence_samples = 0
        return {
            **diagnostic,
            'type': 'wake',
            'angle': self._angle,
            'track_id': self._track_id,
            'slot': slot,
            'keyword': keyword,
            'state': self.state,
        }

    def _process_listening(self, frames, tracks, raw):
        track = self._select_track(tracks)
        if track is None:
            pcm = (raw.copy() if self._track_id is None and raw is not None
                   else np.zeros(len(frames), dtype=np.int16))
        else:
            pcm = frames[:, int(track['slot'])].copy()
            self._track_id = track['id']
        self._command_chunks.append(pcm)
        self._command_elapsed += len(pcm)
        mono = np.ascontiguousarray(pcm.reshape(-1, 1))
        speech = self._speech_result(self.command_vad.process(mono))
        self._silence_samples = 0 if speech else self._silence_samples+len(pcm)

        if self._command_elapsed >= self._max_command_samples:
            return [self._finish_command('timeout')]
        if self._silence_samples >= self._silence_limit:
            return [self._finish_command('silence')]
        return []

    def _select_track(self, tracks):
        if self._angle is None:
            # 没有稳定方向时仍可收指令，但只跟随原轨迹，不转头。
            return next((t for t in tracks if t['id'] == self._track_id), None)
        candidates = []
        for track in tracks:
            angle = float(track['angle'])
            if abs(wrap180(angle-self._angle)) <= self._sector_deg:
                candidates.append(track)
        if not candidates:
            return None
        return max(candidates, key=lambda track: float(track['activity']))

    def _finish_command(self, reason):
        samples = (np.concatenate(self._command_chunks) if self._command_chunks
                   else self._empty_audio())
        if reason == 'rewake':
            # 新唤醒词属于下一段，不把它同时送入上一条命令的 ASR。
            samples = samples[:max(0, len(samples)-len(self._raw_history))]
        event = {
            'type': 'command',
            'consistency': self._consistency,
            'samples': samples,
            'sample_rate': self.rate,
            'reason': reason,
            'angle': self._angle,
            'track_id': self._track_id,
            'state': 'STANDBY',
        }
        self.state = 'STANDBY'
        # 不能清空下一次唤醒已经积累的方向和原麦 KWS 状态。
        self.kws.reset()
        self._history = [self._empty_audio() for _ in range(self.CHANNELS)]
        self._speech = [False]*self.CHANNELS
        self._angle = None
        self._track_id = None
        self._command_chunks = []
        self._command_elapsed = 0
        self._silence_samples = 0
        # 每条指令使用全新的端点检测器，避免上一条的 VAD 状态泄漏。
        self.command_vad = self._make_vad()
        return event
