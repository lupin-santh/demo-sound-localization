"""ST3215 串行总线舵机驱动与声源角映射。"""
import math


class ServoError(RuntimeError):
    pass


def wrap180(angle):
    wrapped = (float(angle)+180) % 360-180
    return 180.0 if wrapped == -180 else wrapped


def pointer_to_servo_angle(pointer_deg, cfg):
    raw_angle = -float(pointer_deg) if cfg.get('mirror', False) else float(pointer_deg)
    raw_angle += cfg.get('angle_offset_deg', 0.0)
    center = cfg.get('center_position', 2048)
    sign = cfg.get('direction_sign', 1)
    if sign not in (-1, 1):
        raise ServoError('direction_sign must be 1 or -1')
    minimum = cfg.get('min_angle_deg', -30.0)
    maximum = cfg.get('max_angle_deg', 30.0)
    candidates = []
    for turns in (-1, 0, 1):
        angle = max(minimum, min(maximum, raw_angle+turns*360))
        position = center+sign*angle*4096/360
        if 0 <= position <= 4095:
            candidates.append(angle)
    for position in (0, 4095):
        angle = (position-center)*360/(sign*4096)
        if minimum <= angle <= maximum:
            candidates.append(angle)
    if not candidates:
        raise ServoError('No reachable servo angle in configured range')
    return min(candidates, key=lambda angle: abs(wrap180(angle-raw_angle)))


def servo_angle_to_position(angle_deg, cfg):
    sign = cfg.get('direction_sign', 1)
    if sign not in (-1, 1):
        raise ServoError('direction_sign must be 1 or -1')
    position = round(cfg.get('center_position', 2048)+sign*float(angle_deg)*4096/360)
    return max(0, min(4095, position))


def position_to_servo_angle(position, cfg):
    sign = cfg.get('direction_sign', 1)
    if sign not in (-1, 1):
        raise ServoError('direction_sign must be 1 or -1')
    return wrap180((int(position)-cfg.get('center_position', 2048))*360/(sign*4096))


class ST3215Servo:
    PING = 0x01
    READ = 0x02
    WRITE = 0x03
    GOAL_POSITION = 42
    PRESENT_POSITION = 56

    def __init__(self, cfg):
        try:
            import serial
        except ImportError as exc:
            raise ServoError('pyserial is required; install requirements-servo.txt') from exc
        self.servo_id = int(cfg.get('servo_id', 1))
        if not 0 <= self.servo_id <= 253:
            raise ServoError('servo_id must be in 0..253')
        try:
            self.serial = serial.Serial(
                port=cfg['device'], baudrate=int(cfg.get('baudrate', 1000000)),
                bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE, timeout=0.12, write_timeout=0.3)
        except Exception as exc:
            raise ServoError(f'Cannot open servo serial port: {exc}') from exc

    @staticmethod
    def _checksum(data):
        return (~sum(data)) & 0xff

    def _send(self, instruction, params=()):
        body = bytes((self.servo_id, len(params)+2, instruction, *params))
        frame = b'\xff\xff'+body+bytes((self._checksum(body),))
        self.serial.reset_input_buffer()
        self.serial.write(frame)
        self.serial.flush()

    def _read_exact(self, size):
        data = self.serial.read(size)
        if len(data) != size:
            raise ServoError(f'Servo response timeout: expected {size} bytes, got {len(data)}')
        return data

    def _read_response(self):
        for _ in range(64):
            if self._read_exact(1) == b'\xff' and self._read_exact(1) == b'\xff':
                break
        else:
            raise ServoError('Servo response header not found')
        servo_id, length = self._read_exact(2)
        if length < 2 or length > 64:
            raise ServoError(f'Invalid servo response length: {length}')
        body = self._read_exact(length)
        error, params, checksum = body[0], body[1:-1], body[-1]
        expected = self._checksum(bytes((servo_id, length))+body[:-1])
        if checksum != expected:
            raise ServoError(f'Servo checksum mismatch: {checksum:02x} != {expected:02x}')
        if servo_id != self.servo_id:
            raise ServoError(f'Unexpected servo ID: {servo_id}')
        if error:
            raise ServoError(f'Servo status error: 0x{error:02x}')
        return params

    def ping(self):
        self._send(self.PING)
        self._read_response()
        return True

    def read_position(self):
        self._send(self.READ, (self.PRESENT_POSITION, 2))
        params = self._read_response()
        if len(params) != 2:
            raise ServoError(f'Invalid position response length: {len(params)}')
        position = params[0] | (params[1] << 8)
        if not 0 <= position <= 4095 or not math.isfinite(position):
            raise ServoError(f'Invalid present position: {position}')
        return position

    def write_goal_position(self, position):
        position = int(position)
        if not 0 <= position <= 4095:
            raise ServoError('Goal position must be in 0..4095')
        self._send(self.WRITE, (self.GOAL_POSITION, position & 0xff, position >> 8))

    def close(self):
        if getattr(self, 'serial', None) is not None:
            self.serial.close()
