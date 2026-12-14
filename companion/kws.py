"""sherpa-onnx 轻量中文 KWS 的多通道流式封装。"""
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL = 'models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01'


class MultiChannelKws:
    def __init__(self, cfg, channels=4):
        try:
            import sherpa_onnx
        except ImportError as exc:
            raise RuntimeError('sherpa-onnx is required for wake-word detection') from exc
        kws_cfg = cfg.get('kws', {})
        model = Path(kws_cfg.get('model_dir', DEFAULT_MODEL))
        if not model.is_absolute():
            model = ROOT/model
        keywords = Path(kws_cfg.get('keywords_file', ROOT/'keywords.txt'))
        if not keywords.is_absolute():
            keywords = ROOT/keywords
        stem = 'epoch-12-avg-2-chunk-16-left-64'
        required = [model/'tokens.txt', keywords]
        required += [model/f'{part}-{stem}.int8.onnx' for part in ('encoder', 'decoder', 'joiner')]
        missing = [str(path) for path in required if not path.is_file()]
        if missing:
            raise RuntimeError('KWS model files missing: '+', '.join(missing))
        self.spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(model/'tokens.txt'),
            encoder=str(model/f'encoder-{stem}.int8.onnx'),
            decoder=str(model/f'decoder-{stem}.int8.onnx'),
            joiner=str(model/f'joiner-{stem}.int8.onnx'),
            num_threads=int(kws_cfg.get('threads', 1)), max_active_paths=4,
            keywords_file=str(keywords), keywords_score=1.0, keywords_threshold=0.25,
            num_trailing_blanks=1, provider='cpu')
        self.rate = int(cfg.get('rate', 16000))
        self.raw_stream = self.spotter.create_stream()
        self.streams = [self.spotter.create_stream() for _ in range(channels)]

    def process(self, channel, pcm, speech):
        if not speech:
            return None
        return self._decode(self.streams[channel], pcm)

    def process_raw(self, pcm):
        return self._decode(self.raw_stream, pcm)

    def _decode(self, stream, pcm):
        samples = np.asarray(pcm, dtype=np.int16).astype(np.float32)/32768.0
        stream.accept_waveform(self.rate, samples)
        detected = None
        while self.spotter.is_ready(stream):
            self.spotter.decode_stream(stream)
            result = self.spotter.get_result(stream)
            if result:
                detected = result
        if detected:
            self.spotter.reset_stream(stream)
        return detected

    def reset(self):
        """仅重置分离声道，原麦流连续检测，命中时由 _decode 重置。"""
        for stream in self.streams:
            self.spotter.reset_stream(stream)
