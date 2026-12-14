import time
import unittest

from companion.servo import (ST3215Servo, pointer_to_servo_angle,
                             position_to_servo_angle, servo_angle_to_position, wrap180)
from companion.worker import ServoWorker


class FakeServo:
    def __init__(self):
        self.position = 2048
        self.writes = []
        self.closed = False

    def ping(self):
        return True

    def read_position(self):
        return self.position

    def write_goal_position(self, position):
        self.writes.append(position)
        self.position = position

    def close(self):
        self.closed = True


class FakeSerial:
    def __init__(self, response):
        self.response = bytearray(response)
        self.written = bytearray()

    def reset_input_buffer(self):
        pass

    def write(self, data):
        self.written.extend(data)

    def flush(self):
        pass

    def read(self, size):
        data = bytes(self.response[:size])
        del self.response[:size]
        return data


class ServoMappingTests(unittest.TestCase):
    def test_pointer_mapping_mirror_wrap_and_limits(self):
        cfg = {'min_angle_deg': -30, 'max_angle_deg': 30}
        self.assertEqual(pointer_to_servo_angle(95, cfg), 30)
        self.assertEqual(pointer_to_servo_angle(350, cfg), -10)
        self.assertEqual(pointer_to_servo_angle(10, dict(cfg, mirror=True)), -10)
        self.assertEqual(pointer_to_servo_angle(350, dict(cfg, angle_offset_deg=30)), 20)
        self.assertEqual(wrap180(-180), 180)
        calibrated = {'center_position': 993, 'min_angle_deg': -150, 'max_angle_deg': 150}
        negative_limit = -993*360/4096
        self.assertEqual(pointer_to_servo_angle(-150, calibrated), 150)
        self.assertEqual(pointer_to_servo_angle(-120, calibrated), negative_limit)
        self.assertEqual(pointer_to_servo_angle(193.62, calibrated), 150)
        self.assertEqual(pointer_to_servo_angle(208.49, calibrated), 150)
        self.assertEqual(pointer_to_servo_angle(150, calibrated), 150)
        self.assertEqual(pointer_to_servo_angle(0, calibrated), 0)

    def test_position_mapping_in_both_directions(self):
        self.assertEqual(servo_angle_to_position(5, {'center_position': 2048}), 2105)
        self.assertEqual(servo_angle_to_position(5, {'center_position': 2048,
                                                    'direction_sign': -1}), 1991)
        self.assertAlmostEqual(position_to_servo_angle(2105, {'center_position': 2048}), 5.01, places=2)

    def test_st3215_read_packet_and_checksum(self):
        serial = FakeSerial(bytes.fromhex('ff ff 01 04 00 00 08 f2'))
        servo = ST3215Servo.__new__(ST3215Servo)
        servo.servo_id = 1
        servo.serial = serial
        self.assertEqual(servo.read_position(), 2048)
        self.assertEqual(serial.written, bytes.fromhex('ff ff 01 04 02 38 02 be'))


class ServoWorkerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            'dry_run': False, 'center_position': 2048, 'direction_sign': 1,
            'min_angle_deg': -30, 'max_angle_deg': 30, 'max_step_deg': 5,
            'deadband_deg': 2, 'min_interval_seconds': 0, 'settle_seconds': 0.01,
        }

    def wait_for(self, events, sequence, status):
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            for event in events:
                if event.get('sequence') == sequence and event['status'] == status:
                    return event
            time.sleep(0.005)
        self.fail(f'Missing servo event {sequence}/{status}: {events}')

    def test_valid_pointer_moves_five_degrees_and_reports_feedback(self):
        fake = FakeServo()
        events = []
        worker = ServoWorker(self.cfg, driver_factory=lambda cfg: fake, emit=events.append)
        try:
            worker.submit(7, 95)
            event = self.wait_for(events, 7, 'completed')
            self.assertEqual(event['pointer_deg'], 95)
            self.assertEqual(event['requested_target_deg'], 30)
            self.assertEqual(event['servo_target_deg'], 5)
            self.assertEqual(event['target_position'], 2105)
            self.assertAlmostEqual(event['servo_actual_deg'], 5.01, places=2)
            self.assertEqual(fake.writes, [2105])
        finally:
            worker.close()
        self.assertTrue(fake.closed)

    def test_full_range_target_reaches_requested_angle_in_one_event(self):
        fake = FakeServo()
        events = []
        worker = ServoWorker(dict(self.cfg, min_angle_deg=-150, max_angle_deg=150,
                                  max_step_deg=180),
                             driver_factory=lambda cfg: fake, emit=events.append)
        try:
            worker.submit(12, 173.41)
            event = self.wait_for(events, 12, 'completed')
            self.assertEqual(event['requested_target_deg'], 150)
            self.assertEqual(event['servo_target_deg'], 150)
            self.assertEqual(event['target_position'], 3755)
            self.assertEqual(fake.writes, [3755])
        finally:
            worker.close()

    def test_unfinished_move_uses_real_feedback_instead_of_false_deadband(self):
        class StalledServo(FakeServo):
            def write_goal_position(self, position):
                self.writes.append(position)

        fake = StalledServo()
        fake.position = 993
        events = []
        worker = ServoWorker(dict(self.cfg, center_position=993,
                                  min_angle_deg=-150, max_angle_deg=150,
                                  max_step_deg=180),
                             driver_factory=lambda cfg: fake, emit=events.append)
        try:
            worker.submit(20, 193.62)
            first = self.wait_for(events, 20, 'feedback_timeout')
            self.assertEqual(first['requested_target_deg'], 150)
            self.assertEqual(first['actual_position'], 993)
            worker.submit(21, 208.49)
            second = self.wait_for(events, 21, 'feedback_timeout')
            self.assertEqual(second['requested_target_deg'], 150)
            self.assertEqual(second['actual_position'], 993)
            self.assertEqual(fake.writes, [2700, 2700])
        finally:
            worker.close()

    def test_out_of_range_current_position_still_moves_only_one_step(self):
        fake = FakeServo()
        fake.position = 614
        events = []
        worker = ServoWorker(self.cfg, driver_factory=lambda cfg: fake, emit=events.append)
        try:
            worker.submit(11, 95)
            event = self.wait_for(events, 11, 'completed')
            self.assertEqual(event['requested_target_deg'], 30)
            self.assertAlmostEqual(event['servo_target_deg'], -121.04, places=2)
            self.assertEqual(fake.writes, [671])
        finally:
            worker.close()

    def test_absolute_wake_targets_use_measured_center_and_fresh_feedback(self):
        fake = FakeServo()
        fake.position = 1538
        events = []
        worker = ServoWorker(dict(self.cfg, center_position=1538, min_angle_deg=-150,
                                  max_angle_deg=150, max_step_deg=180),
                             driver_factory=lambda cfg: fake, emit=events.append)
        try:
            for seq, angle, expected in [(1, 45, 2050), (2, 315, 1026), (3, 0, 1538)]:
                worker.submit(seq, angle)
                self.assertEqual(self.wait_for(events, seq, 'completed')['actual_position'], expected)
            fake.position = 1600
            worker.submit(4, 0)
            self.assertEqual(self.wait_for(events, 4, 'completed')['actual_position'], 1538)
        finally:
            worker.close()

    def test_deadband_does_not_write(self):
        fake = FakeServo()
        events = []
        worker = ServoWorker(self.cfg, driver_factory=lambda cfg: fake, emit=events.append)
        try:
            worker.submit(8, 1)
            self.wait_for(events, 8, 'deadband')
            self.assertEqual(fake.writes, [])
        finally:
            worker.close()

    def test_dry_run_never_opens_hardware(self):
        events = []
        worker = ServoWorker(dict(self.cfg, dry_run=True),
                             driver_factory=lambda cfg: self.fail('hardware opened'),
                             emit=events.append)
        try:
            worker.submit(9, 95)
            event = self.wait_for(events, 9, 'dry_run')
            self.assertIsNone(event['servo_actual_deg'])
            self.assertEqual(event['servo_target_deg'], 5)
        finally:
            worker.close()

    def test_feedback_failure_is_not_reported_as_actual_angle(self):
        class FailingServo(FakeServo):
            def write_goal_position(self, position):
                super().write_goal_position(position)
                self.fail_read = True

            def read_position(self):
                if getattr(self, 'fail_read', False):
                    raise RuntimeError('feedback unavailable')
                return super().read_position()

        fake = FailingServo()
        events = []
        worker = ServoWorker(self.cfg, driver_factory=lambda cfg: fake, emit=events.append)
        try:
            worker.submit(10, 95)
            event = self.wait_for(events, 10, 'motion_error')
            self.assertIsNone(event['servo_actual_deg'])
            self.assertIn('feedback unavailable', event['error'])
        finally:
            worker.close()


if __name__ == '__main__':
    unittest.main()
