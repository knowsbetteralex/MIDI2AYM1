"""python -m midi2aym1 [input.mid ... | pack-aym3 ...]"""
from __future__ import annotations

import argparse
from pathlib import Path
import json
import sys

from .aym3 import MAX_PHRASES
from .bank_export import PROFILES, pack_aym3
from .core import PERCUSSION_MODES, Settings, convert, write_outputs
from .audio import render_wav
from .presets import BUILTIN_PRESET_IDS, make_builtin_preset
from .codec import COMPRESSION_MODES, FORMATS


SOUND_OPTIONS = ('clock', 'loop', 'overflow', 'percussion')


def _common_options(parser):
    parser.add_argument('--clock', type=int, default=None, help='AY clock Hz (default 2000000)')
    parser.add_argument('--loop', action=argparse.BooleanOptionalAction, default=None, help='Loop from the beginning')
    parser.add_argument('--overflow', choices=['steal', 'drop'], default=None)
    parser.add_argument('--percussion', choices=PERCUSSION_MODES, default=None)
    presets = parser.add_mutually_exclusive_group()
    presets.add_argument('--preset', type=Path, help='JSON presets exported/edited by user')
    presets.add_argument('--builtin-preset', choices=BUILTIN_PRESET_IDS, help='Built-in sound preset')
    parser.add_argument('--wav', action='store_true', help='Write AY-emulated WAV')
    parser.add_argument('--csv', action='store_true', help='Write register frames CSV')


def _settings(args):
    if args.builtin_preset:
        cfg = make_builtin_preset(args.builtin_preset)
    elif args.preset:
        cfg = Settings.from_dict(json.loads(args.preset.read_text(encoding='utf8')))
    else:
        cfg = Settings()
    for key in (*SOUND_OPTIONS, 'format', 'compression', 'max_dictionary'):
        if getattr(args, key, None) is not None:
            setattr(cfg, key, getattr(args, key))
    return cfg


def _check_sound_options(args, has_midi):
    if not has_midi and (args.preset or args.builtin_preset or
                         any(getattr(args, key) is not None for key in SOUND_OPTIONS)):
        raise ValueError('AYM repacking preserves source clock, loop and writes; sound options apply to MIDI only')


def _pack(argv):
    parser = argparse.ArgumentParser(prog='python -m midi2aym1 pack-aym3',
        description='Pack ordered MIDI/AYM1/AYM2 tracks. Sound options apply only to MIDI.')
    parser.add_argument('inputs', nargs='+', type=Path, help='SpaceCan order: title, game, victory, game over')
    parser.add_argument('-o', '--output', type=Path, required=True, help='Destination .aym3 bank')
    parser.add_argument('--profile', choices=PROFILES, default='generic')
    parser.add_argument('--asm', type=Path, help='Also write an sjasmplus include')
    parser.add_argument('--max-phrases', type=int, default=MAX_PHRASES, metavar='0..128',
                        help='Shared phrase limit (default 128, 0 disables)')
    parser.add_argument('--track', type=int, help='Export WAV/CSV only for track N (1-based, default all)')
    _common_options(parser)
    args = parser.parse_args(argv)
    try:
        export = pack_aym3(args.inputs, _settings(args), profile=args.profile, max_phrases=args.max_phrases)
        report = export.report
        _check_sound_options(args, any('midi' in row for row in report['tracks']))
        export.write(args.output, asm=args.asm, wav=args.wav, csv=args.csv, track=args.track, preset=args.preset)
        for i, row in enumerate(report['tracks'], 1):
            print(f"{i}. {row['label']} {row['name']} {row['input_bytes']} B / {row['slots']} slots / "
                  f"{row['writes']} writes / loop={row['loop_frame']} / stream={row['stream_bytes']} B")
        print(f"AYM3 {args.output} {report['bytes']} B / {report['phrases']} phrases / "
              f"saved={report['saved_bytes']} B / Z80 data={report['z80_bytes']} B "
              f"(saved={report['z80_saved_bytes']} B)")
        for warning in report['warnings']:
            print('WARNING:', warning)
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(2, f'Error: {exc}\n')


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == 'pack-aym3':
        return _pack(argv[1:])
    parser = argparse.ArgumentParser(description='Convert MIDI (SMF 0/1) or repack AY music to AYM1/AYM2',
                                     epilog='For shared banks run python -m midi2aym1 pack-aym3 --help')
    parser.add_argument('input', nargs='?', type=Path, help='Input MIDI or AYM1/AYM2 file (omit for GUI)')
    parser.add_argument('-o', '--output', type=Path, help='Destination .aym file')
    _common_options(parser)
    parser.add_argument('--format', choices=FORMATS, default=None, help='Output format (default aym1; auto chooses smaller)')
    parser.add_argument('--compression', choices=COMPRESSION_MODES, default=None, help='AYM2 compression (default dictionary)')
    parser.add_argument('--max-dictionary', type=int, default=None, metavar='0..96', help='Maximum AYM2 dictionary entries')
    args = parser.parse_args(argv)
    if not args.input:
        from .gui import main as gui_main
        gui_main()
        return
    try:
        blob, frames, report = convert(args.input, _settings(args))
        is_binary = 'source_format' in report
        _check_sound_options(args, not is_binary)
        dest = args.output or (args.input.with_name(args.input.stem + '.repacked.aym') if is_binary
                               else args.input.with_suffix('.aym'))
        if dest.resolve() == args.input.resolve():
            raise ValueError('output must differ from the source file')
        write_outputs(dest, blob, frames, report, csv=args.csv)
        if args.wav:
            dest.with_suffix('.wav').write_bytes(render_wav(frames, report['clock_hz']))
        print(f"{report['format'].upper()} {dest}: {len(blob)} bytes / {len(frames)} frames / "
              f"peak voices={report['peak_polyphony']} / lost={report['lost_note_instances']}")
        c = report['compression']
        print(f"AYM1={c['aym1_bytes']} B, AYM2={c['aym2_bytes']} B, "
              f"saved={c['saved_bytes']} B ({c['saved_percent']}%), dictionary={c['dictionary_entries']}")
        for warning in report['warnings']:
            print('WARNING:', warning)
    except (OSError, ValueError) as exc:
        parser.exit(2, f'Error: {exc}\n')


if __name__ == '__main__':
    main()
