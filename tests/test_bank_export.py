"""Batch conversion, output protection and playback of assembled AYM3 data."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import mido

from midi2aym1.__main__ import main
from midi2aym1.audio import render_wav
from midi2aym1.aym3 import read_bank
from midi2aym1.bank_export import SPACECAN_LABELS, pack_aym3
from midi2aym1.codec import RegisterStream, decode_trace, encode_stream, frames_from_stream, transcode
from midi2aym1.core import Settings, convert

FIXTURES = Path(__file__).parent / 'fixtures' / 'spacecan'
INPUTS = [FIXTURES / f'{name}.aym' for name in ('main_menu', 'midiver', 'victory', 'game_over')]


def player(memory, start, table, intro):
    """Tick the relocated DB/DW image with one return address, including STOP."""
    def word(address):
        return struct.unpack_from('<H', memory, address)[0]

    pc, loop = start, word(start - 2) if intro else start
    wait = 0
    saved = None
    while True:
        if wait:
            wait -= 1
            yield ()
            continue
        writes = []
        for _ in range(64):  # guard a malformed cycle
            op = memory[pc]
            pc += 1
            if op < 14:
                writes.append((op, memory[pc]))
                pc += 1
            elif op == 14:
                pc = loop
            elif op == 15:
                yield ((7, 63), (8, 0), (9, 0), (10, 0))
                return
            elif op < 127:
                wait = op - 16
                yield tuple(writes)
                break
            elif op == 127:
                pc, saved = saved, None
            else:
                saved, pc = pc, word(table + (op - 128) * 2)
        else:
            raise AssertionError('no WAIT or STOP')


class BankExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.dest = self.folder / 'music.aym3'
        self.asm = self.folder / 'music_aym3.inc'

    def cli(self, *args):
        with redirect_stdout(StringIO()):
            main(['pack-aym3', '-o', str(self.dest), *map(str, args)])

    def test_aym2_spacecan_baseline_and_deterministic_export(self):
        paths = []
        for source in INPUTS:
            path = self.folder / source.name
            path.write_bytes(transcode(source.read_bytes()))
            paths.append(path)
        self.cli('--profile', 'spacecan', '--asm', self.asm, *paths)
        first = self.dest.read_bytes(), self.asm.read_bytes(), self.dest.with_suffix('.report.json').read_bytes()
        self.cli('--profile', 'spacecan', '--asm', self.asm, *paths)
        self.assertEqual(first, (self.dest.read_bytes(), self.asm.read_bytes(),
                                 self.dest.with_suffix('.report.json').read_bytes()))
        report = json.loads(first[2])
        for key, value in dict(input_bytes=4645, bytes=3078, slots=4535, writes=3794, phrases=79,
                               stream_bytes=2509, phrase_body_bytes=379, phrase_pointer_bytes=158,
                               pc_overhead_bytes=32, loop_pointer_bytes=0, z80_bytes=3046,
                               saved_bytes=1567, z80_saved_bytes=1599, larger_than_inputs=False).items():
            self.assertEqual(report[key], value, key)
        self.assertEqual([row['name'] for row in report['tracks']], [p.name for p in paths])
        self.assertEqual([row['label'] for row in report['tracks']], list(SPACECAN_LABELS))
        self.assertEqual(first[0], pack_aym3(INPUTS).blob)
        self.assertNotIn(b'INCBIN', first[1])
        self.assertIn(b'AYM3_HAS_INTRO EQU 0', first[1])
        self.assertIn(b'DW AYM3_PHRASE_000', first[1])

    def test_mixed_midi_and_aym_preview_and_retrigger_csv(self):
        source = self.folder / 'new.mid'
        midi = mido.MidiFile(type=0)
        midi.tracks.append(mido.MidiTrack([mido.Message('note_on', note=64),
                                          mido.Message('note_off', note=64, time=240)]))
        midi.save(source)
        ay = self.folder / 'r13.aym'
        initial = decode_trace(INPUTS[-1].read_bytes()).commands[0]
        original = RegisterStream((initial, b'\x80\x00\x20\x09', b'\x80\x00\x20\x09'), 2_000_000)
        ay.write_bytes(encode_stream(original, format='aym2')[0])
        self.cli('--loop', '--max-phrases', 0, '--percussion', 'off', '--wav', '--csv', source, ay)
        bank = read_bank(self.dest.read_bytes())
        self.assertFalse(bank.phrases)
        self.assertEqual(bank.tracks[0].loop_frame, 0)
        self.assertEqual(bank.tracks[1], original)
        _, frames, _ = convert(source, Settings(loop=True, percussion='off'))
        self.assertEqual(frames_from_stream(bank.tracks[0]), frames)
        self.assertEqual((self.folder / 'music.001.wav').read_bytes(), render_wav(frames, original.clock))
        writes = (self.folder / 'music.002.writes.csv').read_text()
        self.assertTrue(writes.endswith('1,13,9\n2,13,9\n'))
        self.assertEqual(len((self.folder / 'music.002.frames.csv').read_text().splitlines()), 4)
        self.cli('--wav', '--csv', '--track', 1, ay)
        self.assertEqual(self.dest.with_suffix('.wav').read_bytes(),
                         render_wav(frames_from_stream(original), original.clock))
        self.assertTrue(json.loads(self.dest.with_suffix('.report.json').read_text())['larger_than_inputs'])

    def test_invalid_cli_and_output_collisions_preserve_inputs(self):
        ay = self.folder / 'original.aym'
        data = INPUTS[-1].read_bytes()
        ay.write_bytes(data)
        wrong = self.folder / 'wrong.aym'
        wrong.write_bytes(data[:12] + struct.pack('<I', 1_773_400) + data[16:])
        with self.assertRaisesRegex(ValueError, 'wrong.aym'):
            pack_aym3([ay, wrong])
        with self.assertRaisesRegex(ValueError, 'wrong.aym'):
            pack_aym3([wrong] * 4, profile='spacecan')
        self.assertEqual(pack_aym3([wrong]).report['clock_hz'], 1_773_400)
        for args in [('--profile', 'spacecan'), ('--clock', 1773400), ('--loop',),
                     ('--builtin-preset', 'default'), ('--max-phrases', 129), ('--track', 0),
                     ('--asm', ay), ('--asm', self.dest), ('--asm', self.dest.with_suffix('.report.json')),
                     ('--asm', self.dest.with_suffix('.writes.csv'), '--csv'), ('-o', ay)]:
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                self.cli(ay, *args)
            self.assertEqual(exc.exception.code, 2)
            self.assertFalse(self.dest.exists())
            self.assertEqual(ay.read_bytes(), data)
        sidecar = self.dest.with_suffix('.wav')
        sidecar.write_bytes(data)
        with self.assertRaises(ValueError):
            pack_aym3([sidecar]).write(self.dest, wav=True)
        self.assertEqual(sidecar.read_bytes(), data)
        self.assertFalse(self.dest.exists())

    def test_verification_fails_before_publication(self):
        original = decode_trace(INPUTS[-1].read_bytes())
        bad = RegisterStream((original.commands[0], b'\x80\x00\x20\x09'), original.clock)
        with patch('midi2aym1.aym3.decode_aym3', return_value=(bad,)):
            with self.assertRaisesRegex(ValueError, r'track 1, frame 1: .*got \(13, 9\)'):
                pack_aym3([INPUTS[-1]]).write(self.dest, asm=self.asm)
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.asm.exists())

    @unittest.skipUnless(shutil.which('sjasmplus'), 'sjasmplus not on PATH')
    def test_sjasmplus_relocation_both_loop_modes_and_second_pass(self):
        song = decode_trace(INPUTS[0].read_bytes())
        intro = self.folder / 'intro.aym'
        intro.write_bytes(encode_stream(RegisterStream(song.commands, song.clock, 5))[0])
        wrapper = self.folder / 'check.asm'
        wrapper.write_text('    ORG #8000\n    INCLUDE "music_aym3.inc"\n    DW '
                           + ', '.join(SPACECAN_LABELS) + ', AYM3_PHRASES, AYM3_HAS_INTRO\n')
        for paths, has_intro, limit in [(INPUTS, False, 128), ([intro, *INPUTS[1:]], True, 128),
                                         ([intro, *INPUTS[1:]], True, 0)]:
            with self.subTest(intro=has_intro, limit=limit):
                result = pack_aym3(paths, profile='spacecan', max_phrases=limit)
                result.write(self.dest, asm=self.asm)
                self.assertEqual(result.report['loop_pointer_bytes'], 8 if has_intro else 0)
                compiled = subprocess.run(['sjasmplus', '--raw=out.bin', wrapper.name],
                                          cwd=self.folder, capture_output=True, timeout=15)
                self.assertEqual(compiled.returncode, 0, compiled.stderr)
                raw = (self.folder / 'out.bin').read_bytes()
                self.assertEqual(len(raw) - 12, result.report['z80_bytes'])
                *starts, table, flag = struct.unpack('<6H', raw[-12:])
                self.assertEqual(flag, has_intro)
                memory = bytes(0x8000) + raw[:-12]
                bank = read_bank(self.dest.read_bytes())
                for start, stream, loop, path in zip(starts, bank.streams, bank.loops, paths):
                    self.assertEqual(memory[start:start + len(stream)], stream)
                    if has_intro:
                        self.assertEqual(struct.unpack_from('<H', memory, start - 2)[0],
                                         0 if loop is None else start + loop)
                    trace = decode_trace(path.read_bytes())
                    slots = list(trace.slots())
                    ticks = player(memory, start, table, flag)
                    self.assertEqual([next(ticks) for _ in slots], slots)
                    if trace.loop_frame is not None:
                        repeat = slots[trace.loop_frame:]
                        self.assertEqual([next(ticks) for _ in repeat], repeat)
                    else:
                        self.assertEqual(next(ticks), ((7, 63), (8, 0), (9, 0), (10, 0)))
                        self.assertIsNone(next(ticks, None))
                for i, body in enumerate(bank.phrases):
                    pos = struct.unpack_from('<H', memory, table + 2 * i)[0]
                    self.assertEqual(memory[pos:pos + len(body)], body)
