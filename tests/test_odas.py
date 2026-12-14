import unittest

from companion.odas import JsonStreamParser, tracks_from_message


class OdasParsingTests(unittest.TestCase):
    def test_fragmented_json_stream(self):
        parser = JsonStreamParser()
        self.assertEqual(parser.feed(b'{"timeStamp":1,"src":'), [])
        messages = parser.feed(b'[]}\n{"timeStamp":2,"src":[]}')
        self.assertEqual([message['timeStamp'] for message in messages], [1, 2])

    def test_tracks_use_physical_clockwise_angle_and_slot(self):
        message = {'src': [
            {'id': 9, 'x': 1, 'y': 0, 'activity': 0.8},
            {'id': 10, 'x': 0, 'y': -1, 'activity': 0.7},
            {'id': 11, 'x': -1, 'y': 0, 'activity': 0.6},
            {'id': 12, 'x': 0, 'y': 1, 'activity': 0.5},
        ]}
        tracks = tracks_from_message(message, {})
        self.assertEqual([track['angle'] for track in tracks], [90, 180, 270, 0])
        self.assertEqual([track['slot'] for track in tracks], [0, 1, 2, 3])
        mirrored = tracks_from_message(message, {'mirror': True, 'angle_offset_deg': 10})
        self.assertEqual([track['angle'] for track in mirrored], [280, 190, 100, 10])
        reversed_odas = tracks_from_message(message, {'odas': {'direction_offset_deg': 180}})
        self.assertEqual([track['angle'] for track in reversed_odas], [270, 0, 90, 180])


if __name__ == '__main__':
    unittest.main()
