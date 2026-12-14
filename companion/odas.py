"""ODAS 原始音频、SST 轨迹与 SSS 四路音频的本地桥接。"""
from collections import deque
import json
import math
from pathlib import Path
import queue
import select
import socket
import subprocess
import threading
import time

import numpy as np

from sound_direction.audio import Capture
from sound_direction.localization import Localizer


ROOT = Path(__file__).resolve().parent.parent


def tracks_from_message(message, cfg):
    tracks = []
    for slot, item in enumerate(message.get('src', [])[:4]):
        x, y = float(item['x']), float(item['y'])
        if not math.isfinite(x) or not math.isfinite(y) or math.hypot(x, y) < 1e-6:
            continue
        angle = math.degrees(math.atan2(x, y))+cfg.get('odas', {}).get('direction_offset_deg', 0.0)
        if cfg.get('mirror', False):
            angle = -angle
        tracks.append({
            'slot': slot, 'id': int(item.get('id', 0)),
            'angle': (angle+cfg.get('angle_offset_deg', 0.0)) % 360,
            'activity': float(item.get('activity', 0.0)),
        })
    return tracks


class JsonStreamParser:
    def __init__(self):
        self.buffer = ''
        self.decoder = json.JSONDecoder()

    def feed(self, data):
        self.buffer += data.decode('utf-8', errors='strict')
        messages = []
        while True:
            self.buffer = self.buffer.lstrip()
            if not self.buffer:
                break
            try:
                message, end = self.decoder.raw_decode(self.buffer)
            except json.JSONDecodeError:
                if len(self.buffer) > 1024*1024:
                    raise ValueError('ODAS JSON stream exceeds 1 MiB without a complete message')
                break
            messages.append(message)
            self.buffer = self.buffer[end:]
        return messages


class OdasService:
    def __init__(self, cfg, on_audio, on_error=None, wav_path=None):
        self.cfg = dict(cfg)
        self.odas_cfg = cfg.get('odas', {})
        self.on_audio = on_audio
        self.on_error = on_error or (lambda exc: None)
        self.wav_path = wav_path
        self.stop = threading.Event()
        self.process = None
        self.capture = None
        self.listeners = {}
        self.connections = {}
        self.threads = []
        # 每个 512 样本的输入块对应一帧 SST 和一帧 SSS。两个 socket
        # 到达顺序不固定，按帧配对，避免批量到达时读到其他时刻的轨迹。
        self.directions = queue.Queue(maxsize=64)
        self.track_frames = queue.Queue(maxsize=64)
        self.log_lines = deque(maxlen=80)

    def _listen(self, name, port):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(('127.0.0.1', port))
        server.listen(1)
        server.setblocking(False)
        self.listeners[name] = server

    def start(self):
        binary = Path(self.odas_cfg.get('binary', '/home/lupin/odas/build/bin/odaslive'))
        config = Path(self.odas_cfg.get('config', ROOT/'config/va60x_odas.cfg'))
        if not binary.is_file():
            raise RuntimeError(f'ODAS executable missing: {binary}')
        if not config.is_file():
            raise RuntimeError(f'ODAS config missing: {config}')
        self._listen('raw', 9005)
        self._listen('sst', 9000)
        self._listen('sss', 10000)
        self.process = subprocess.Popen(
            [str(binary), '-c', str(config)], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1)
        self._start_thread(self._process_log, 'odas-log')
        self._accept_all()
        self._start_thread(self._sst_loop, 'odas-sst')
        self._start_thread(self._sss_loop, 'odas-sss')
        self._start_thread(self._capture_loop, 'odas-capture')

    def _start_thread(self, target, name):
        thread = threading.Thread(target=target, daemon=True, name=name)
        self.threads.append(thread)
        thread.start()

    def _accept_all(self):
        pending = dict(self.listeners)
        deadline = time.monotonic()+10
        while pending and not self.stop.is_set():
            if self.process.poll() is not None:
                raise RuntimeError('ODAS exited during socket connection: '+self.log_text())
            if time.monotonic() > deadline:
                raise RuntimeError('ODAS socket connection timed out: '+', '.join(pending))
            ready, _, _ = select.select(list(pending.values()), [], [], 0.2)
            for server in ready:
                name = next(key for key, value in pending.items() if value is server)
                connection, _ = server.accept()
                connection.settimeout(1.0)
                self.connections[name] = connection
                del pending[name]

    def _process_log(self):
        for line in self.process.stdout:
            self.log_lines.append(line.rstrip())
        self.process.stdout.close()

    def log_text(self):
        return ' | '.join(self.log_lines) or 'no ODAS output'

    def _sst_loop(self):
        parser = JsonStreamParser()
        connection = self.connections['sst']
        try:
            while not self.stop.is_set():
                try:
                    data = connection.recv(8192)
                except socket.timeout:
                    continue
                if not data:
                    raise RuntimeError('ODAS SST connection closed')
                for message in parser.feed(data):
                    tracks = tracks_from_message(message, self.cfg)
                    self.track_frames.put(tracks, timeout=1)
        except Exception as exc:
            if not self.stop.is_set():
                self.on_error(exc)

    def _read_exact(self, connection, size):
        data = bytearray()
        while len(data) < size and not self.stop.is_set():
            try:
                chunk = connection.recv(size-len(data))
            except socket.timeout:
                continue
            if not chunk:
                raise RuntimeError('ODAS SSS connection closed')
            data.extend(chunk)
        return bytes(data)

    def _sss_loop(self):
        connection = self.connections['sss']
        frame_samples = int(self.odas_cfg.get('hop_size', 512))
        channels = int(self.odas_cfg.get('separated_channels', 4))
        packet_size = frame_samples*channels*2
        try:
            while not self.stop.is_set():
                packet = self._read_exact(connection, packet_size)
                if len(packet) != packet_size:
                    continue
                frames = np.frombuffer(packet, dtype='<i2').reshape(frame_samples, channels).copy()
                try:
                    direction = self.directions.get(timeout=1)
                    tracks = self.track_frames.get(timeout=1)
                except queue.Empty:
                    raise RuntimeError('ODAS input/SST/SSS frame synchronization lost')
                self.on_audio(frames, tracks, direction)
        except Exception as exc:
            if not self.stop.is_set():
                self.on_error(exc)

    def _capture_loop(self):
        try:
            if self.cfg['frame_size'] != self.odas_cfg.get('hop_size', 512):
                raise ValueError('ODAS hop_size must equal frame_size')
            localizer = Localizer(self.cfg)
            wake_channel = self.cfg.get('kws', {}).get('raw_channel')
            if wake_channel is not None and wake_channel not in self.cfg['mic_channels']:
                raise ValueError('kws.raw_channel must select a physical microphone')
            self.capture = Capture(self.cfg, self.wav_path)
            connection = self.connections['raw']
            for pcm in self.capture.frames():
                if self.stop.is_set():
                    break
                # 用原始六麦的到达时间差独立定位，分离后的单声道没有这些信息。
                result = localizer.process(pcm)
                if wake_channel is not None:
                    result['wake_pcm'] = pcm[:, wake_channel].copy()
                self.directions.put(result, timeout=1)
                connection.sendall(pcm.tobytes())
                if self.wav_path:
                    self.stop.wait(self.cfg['frame_size']/self.cfg['rate'])
        except Exception as exc:
            if not self.stop.is_set():
                self.on_error(exc)
        finally:
            if self.capture is not None:
                self.capture.close()

    def close(self):
        self.stop.set()
        if self.capture is not None:
            self.capture.close()
        for connection in self.connections.values():
            try:
                connection.close()
            except OSError:
                pass
        for listener in self.listeners.values():
            listener.close()
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        current = threading.current_thread()
        for thread in self.threads:
            if thread is not current:
                thread.join(timeout=1)
