"""Normative AYM3 vector, register events, compression and invalid banks."""
from pathlib import Path
import random
import struct
import unittest

from midi2aym1.aym3 import decode_aym3, encode_aym3, read_bank
from midi2aym1.codec import RegisterStream, decode_trace, transcode

FIXTURES = Path(__file__).parent / 'fixtures' / 'spacecan'
CLOCK = 2_000_000
VECTOR = bytes.fromhex(
    '41 59 4D 33 01 32 01 01 32 00 00 00 80 84 1E 00 '
    '16 00 2B 00 2E 00 00 01 01 00 02 00 03 00 04 00 '
    '05 00 07 3E 08 08 09 00 0A 00 10 80 80 0E 0D 09 11 7F')
WRITES = VECTOR[22:42]
INITIAL = bytes.fromhex('80 bf 07 01 00 00 00 00 00 3e 08 00 00')
R13 = bytes.fromhex('80 00 20 09')


def single(stream, phrases=(), loop=None):
    start = 20 + 2 * len(phrases)
    offsets = []
    end = start + len(stream)
    for phrase in phrases:
        offsets.append(end)
        end += len(phrase)
    return (struct.pack('<4sBBBBHHIHH', b'AYM3', 1, 50, 1, len(phrases), end, 0,
                        CLOCK, start, 0 if loop is None else start + loop)
            + struct.pack(f'<{len(offsets)}H', *offsets) + stream + b''.join(phrases))


class Aym3Tests(unittest.TestCase):
    def assertTrace(self, expected, actual):
        self.assertEqual(expected.clock, actual.clock)
        self.assertEqual(expected.loop_frame, actual.loop_frame)
        self.assertEqual(list(expected.slots()), list(actual.slots()))

    def test_literal_intro_vector(self):
        track, = decode_aym3(VECTOR)
        self.assertEqual(track.clock, CLOCK)
        self.assertEqual(track.loop_frame, 1)
        self.assertEqual(track.commands, (INITIAL, R13, b'\x01', R13, b'\x01'))
        repeat = RegisterStream(track.commands[track.loop_index:], track.clock)
        self.assertEqual(list(repeat.slots()), [((13, 9),), ()] * 2)

    def test_wait_boundaries_and_loop_on_empty_slot(self):
        for n, encoded in [(1, b'\x10'), (111, b'\x7e'), (112, b'\x7e\x10')]:
            commands = (INITIAL,) if n == 1 else (INITIAL, bytes([n - 1]))
            trace = RegisterStream(commands, CLOCK, 0)
            self.assertEqual(encode_aym3([trace], max_phrases=0),
                             single(WRITES + encoded + b'\x0e', loop=0))
        trace = RegisterStream((INITIAL, b'\x03', b'\x7f', R13, R13), CLOCK, 2)
        blob = encode_aym3([trace], max_phrases=0)
        self.assertEqual(blob, single(WRITES + bytes.fromhex('13 7e 1f 0d 09 10 0d 09 10 0e'), loop=21))
        self.assertTrace(trace, decode_aym3(blob)[0])

    def test_write_only_wait_only_ff_and_operand_bytes(self):
        bodies = [WRITES[:8] + b'\x7f', WRITES[8:] + b'\x7f', b'\x10\x11\x7f']
        bodies.extend([b'\x10\x7f'] * 124)
        bodies.append(bytes.fromhex('00 7f 02 80 04 ff 07 3f 08 1f 0d 0f 7f'))
        blob = single(bytes.fromhex('80 81 82 ff 10 0f'), bodies)
        trace, = decode_aym3(blob)
        self.assertEqual(list(trace.slots())[1:], [(), (), ((0, 127), (2, 128), (4, 255),
                                                           (7, 63), (8, 31), (13, 15))])
        self.assertIsNone(trace.loop_frame)
        # A legal phrase can be longer than the encoder's 44-command search limit.
        trace, = decode_aym3(single(WRITES + b'\x80\x0f', [b'\x10' * 45 + b'\x7f']))
        self.assertEqual(len(list(trace.slots())), 45)

    def test_header_directory_and_loop_validation(self):
        for n in range(len(VECTOR)):
            with self.subTest(n=n), self.assertRaises(ValueError):
                decode_aym3(VECTOR[:n])
        for offset, value in ((0, 0), (4, 2), (5, 60), (6, 0), (6, 255), (7, 129),
                              (8, 49), (10, 1), (16, 21), (16, 23), (20, 22), (20, 50),
                              (20, 45), (20, 47), (18, 0), (18, 21), (18, 23),
                              (18, 24), (18, 45), (18, 46), (18, 255)):
            broken = bytearray(VECTOR)
            broken[offset] = value
            with self.subTest(offset=offset, value=value), self.assertRaises(ValueError):
                decode_aym3(broken)
        with self.assertRaises(ValueError):
            decode_aym3(VECTOR[:12] + bytes(4) + VECTOR[16:])

    def test_validation_of_unused_bodies_and_expanded_slots(self):
        valid = WRITES + b'\x10\x0f'
        for body in ('', '7f', '10', '00 7f', '10 7f 7f', '80 7f', '0e 7f', '0f 7f',
                     '07 40 7f', '06 20 7f', '01 10 7f', '08 20 7f', '0d 10 7f', '02 00 02 00 7f'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                decode_aym3(single(valid, [bytes.fromhex(body)]))
        for tail in ('', '0f', '10 0e', '10 7f 0f', '10 00 0f', '10 0f 0f', '10 80 0f',
                     '10 07 40 10 0f', '10 00 00 0f', '08 09 10 0f', '10 0d 09 0d 09 10 0f'):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                decode_aym3(single(WRITES + bytes.fromhex(tail)))
        for bad in (single(b'\x10\x0f'), single(WRITES[2:] + b'\x10\x0f'),
                    single(WRITES + b'\x80\x10\x0f', [b'\x0a\x01\x7f']),
                    single(WRITES + b'\x80\x08\x00\x10\x0f', [b'\x0b\x00\x7f']),
                    single(WRITES + b'\x80\x10\x0e', [b'\x0b\x00\x7f'], loop=21),
                    single(WRITES + b'\x10\x0e', loop=21)):
            with self.assertRaises(ValueError):
                decode_aym3(bad)

    def test_size_duration_and_option_limits(self):
        trace = RegisterStream((INITIAL,), CLOCK)
        self.assertEqual(len(decode_aym3(encode_aym3([trace] * 255))), 255)
        for tracks in ([], [trace] * 256, [RegisterStream((INITIAL,), 0)],
                       [trace, RegisterStream((INITIAL,), CLOCK - 1)]):
            with self.assertRaises(ValueError):
                encode_aym3(tracks)
        for limit in (-1, 129, True, 0.1):
            with self.assertRaises(ValueError):
                encode_aym3([trace], max_phrases=limit)
        # Exactly 65,535 bytes without a dictionary, then one extra byte.
        commands = (INITIAL,) + (R13,) * 21831
        self.assertEqual(len(encode_aym3([RegisterStream(commands, CLOCK)], max_phrases=0)), 65535)
        with self.assertRaisesRegex(ValueError, '65535'):
            encode_aym3([RegisterStream(commands + (R13,), CLOCK)], max_phrases=0)
        self.assertLess(len(encode_aym3([RegisterStream(commands + (R13,), CLOCK)])), 65535)
        million = WRITES + b'\x80' * 9 + b'\x7e' * 9 + b'\x10'
        phrase = [b'\x7e' * 1000 + b'\x7f']
        decode_aym3(single(million + b'\x0f', phrase))
        with self.assertRaisesRegex(ValueError, 'duration'):
            decode_aym3(single(million + b'\x10\x0f', phrase))

    def test_random_events_and_loop_boundaries(self):
        rng = random.Random(20261221)
        tracks = []
        for i in range(10):
            commands = [INITIAL]
            for _ in range(80):
                commands.append(rng.choice([INITIAL, R13, R13, b'\x80\0\0',
                                            bytes([rng.randint(1, 127)]),
                                            b'\x80\x01\x00' + bytes([rng.randrange(256)])]))
            tracks.append(RegisterStream(tuple(commands), CLOCK, rng.randrange(len(commands))))
        for limit in (0, 1, 128):
            blob = encode_aym3(tracks, max_phrases=limit)
            self.assertLessEqual(blob[7], limit)
            for source, decoded in zip(tracks, decode_aym3(blob), strict=True):
                self.assertTrace(source, decoded)

    def test_pinned_inputs_and_gol(self):
        inputs = [(FIXTURES / f'{name}.aym').read_bytes()
                  for name in ('main_menu', 'midiver', 'victory', 'game_over')]
        tracks = [decode_trace(data) for data in inputs]
        blob = encode_aym3(tracks)
        self.assertEqual(blob, encode_aym3([decode_trace(transcode(data)) for data in inputs]))
        bank = read_bank(blob)
        self.assertEqual((len(blob), len(bank.phrases), sum(map(len, bank.phrases))), (3078, 79, 379))
        self.assertEqual(list(map(len, bank.streams)), [1053, 1349, 77, 30])
        for source, decoded in zip(tracks, bank.tracks, strict=True):
            self.assertTrace(source, decoded)
        gol = decode_trace((FIXTURES / 'gol.aym').read_bytes())
        solo = encode_aym3([gol])
        self.assertEqual((len(solo), solo[7]), (5910, 128))
        self.assertTrace(gol, decode_aym3(solo)[0])
