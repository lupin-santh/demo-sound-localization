"""在后台执行最新声源方向对应的舵机目标。"""
import json
import queue
import threading
import time

from .servo import (ST3215Servo, pointer_to_servo_angle, position_to_servo_angle,
                    servo_angle_to_position, wrap180)


class ServoWorker:
    def __init__(self, cfg, driver_factory=ST3215Servo, emit=None):
        self.cfg = dict(cfg)
        self.driver_factory = driver_factory
        self.emit = emit or self._print
        self.jobs = queue.Queue(maxsize=1)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name='servo-direction')
        self.thread.start()

    @staticmethod
    def _print(event):
        print(json.dumps(event, ensure_ascii=False), flush=True)

    def submit(self, sequence, pointer_deg):
        if self.stop.is_set() or not self.thread.is_alive():
            return False
        event = (sequence, float(pointer_deg))
        while True:
            try:
                self.jobs.put_nowait(event)
                return True
            except queue.Full:
                try:
                    self.jobs.get_nowait()
                except queue.Empty:
                    pass

    def _log(self, status, sequence=None, pointer=None, requested=None, target=None,
             target_position=None, actual_position=None, error=None):
        actual_angle = None
        if actual_position is not None:
            try:
                actual_angle = round(position_to_servo_angle(actual_position, self.cfg), 2)
            except Exception:
                actual_angle = None
        event = {
            'timestamp': round(time.time(), 3), 'sequence': sequence,
            'pointer_deg': None if pointer is None else round(pointer, 2),
            'requested_target_deg': None if requested is None else round(requested, 2),
            'servo_target_deg': None if target is None else round(target, 2),
            'target_position': target_position, 'actual_position': actual_position,
            'servo_actual_deg': actual_angle, 'status': status,
        }
        if error:
            event['error'] = str(error)
        self.emit(event)

    def _run(self):
        driver = None
        last_target = 0.0
        actual_position = None
        last_command = 0.0
        try:
            if not self.cfg.get('dry_run', True):
                driver = self.driver_factory(self.cfg)
                driver.ping()
                actual_position = driver.read_position()
                current = position_to_servo_angle(actual_position, self.cfg)
                last_target = current
            self._log('ready', actual_position=actual_position)
            while not self.stop.is_set():
                try:
                    sequence, pointer = self.jobs.get(timeout=0.1)
                except queue.Empty:
                    continue
                try:
                    if driver is not None:
                        # 上次动作后可能有外力或掉电，按本次唤醒时的实测位置判断死区。
                        actual_position = driver.read_position()
                        last_target = position_to_servo_angle(actual_position, self.cfg)
                    requested = pointer_to_servo_angle(pointer, self.cfg)
                    difference = wrap180(requested-last_target)
                    if abs(difference) < self.cfg.get('deadband_deg', 2.0):
                        self._log('deadband', sequence, pointer, requested,
                                  actual_position=actual_position)
                        continue
                    wait = self.cfg.get('min_interval_seconds', 0.2)-(time.monotonic()-last_command)
                    if wait > 0 and self.stop.wait(wait):
                        break
                    max_step = self.cfg.get('max_step_deg', 5.0)
                    if max_step <= 0:
                        raise ValueError('max_step_deg must be positive')
                    step = max(-max_step, min(max_step, difference))
                    target = wrap180(last_target+step)
                    target_position = servo_angle_to_position(target, self.cfg)
                    status = 'dry_run'
                    if driver is not None:
                        driver.write_goal_position(target_position)
                        last_command = time.monotonic()
                        deadline = last_command+self.cfg.get('settle_seconds', 1.0)
                        tolerance = self.cfg.get('position_tolerance', 12)
                        while True:
                            if self.stop.wait(0.1):
                                break
                            actual_position = driver.read_position()
                            if abs(actual_position-target_position) <= tolerance:
                                status = 'completed'
                                break
                            if time.monotonic() >= deadline:
                                status = 'feedback_timeout'
                                break
                        if self.stop.is_set():
                            break
                        last_target = position_to_servo_angle(actual_position, self.cfg)
                    else:
                        last_target = target
                    self._log(status, sequence, pointer, requested, target,
                              target_position, actual_position)
                except Exception as exc:
                    actual_position = None
                    self._log('motion_error', sequence, pointer,
                              actual_position=actual_position, error=exc)
                    break
        except Exception as exc:
            self._log('init_error', actual_position=actual_position, error=exc)
        finally:
            if driver is not None:
                driver.close()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)
