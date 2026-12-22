"""AYM3 v1 shared-phrase banks. All offsets are relative to the file, never RAM."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import zip_longest
import struct

from .codec import FPS, MAX_FRAMES, RegisterStream, _validate_values

HEADER = struct.Struct('<4sBBBBHHI')
MAX_PHRASES = 128
SEARCH_LIMIT = 44
PACKER_VERSION = 'aym3-v1/1'
LOOP, STOP, RETURN, CALL = 0x0e, 0x0f, 0x7f, 0x80
MAX_WAIT = 111


@dataclass(frozen=True)
class Bank:
    """Validated commands (including terminators) and first-pass event traces."""
    tracks: tuple[RegisterStream, ...]
    streams: tuple[bytes, ...]
    loops: tuple[int | None, ...]  # byte offsets within streams
    phrases: tuple[bytes, ...]

    @property
    def has_intro(self):
        return any(self.loops)


def _operations(block, terminal):
    """Parse one bounded region. WRITE operands never participate in dispatch."""
    if len(block) < 2 or block[-1] != terminal:
        raise ValueError('empty AYM3 region or missing terminator')
    pos = 0
    last_register = -1
    while pos < len(block) - 1:
        offset = pos
        op = block[pos]
        pos += 1
        value = None
        if op < LOOP:
            if pos == len(block) - 1:
                raise ValueError('truncated AYM3 WRITE')
            value = block[pos]
            pos += 1
            _validate_values(1 << op, (value,))
            if op <= last_register:
                raise ValueError('AYM3 registers must increase within a slot')
            last_register = op
        elif STOP < op < RETURN:
            last_register = -1
        elif op >= CALL and terminal != RETURN:
            last_register = -1  # order across calls is checked after expansion
        else:
            raise ValueError('illegal AYM3 control flow or nested CALL')
        yield offset, op, value


def _decode_track(stream, loop, phrases, clock):
    commands = []
    loop_index = None
    mask = frames = 0
    values = bytearray()
    terminal = STOP if loop is None else LOOP
    for offset, op, value in _operations(stream, terminal):
        if offset == loop:
            if mask:
                raise ValueError('AYM3 loop inside a slot')
            loop_index = len(commands)
        if op >= CALL:
            if op - CALL >= len(phrases):
                raise ValueError('AYM3 phrase index out of bounds')
            operations = phrases[op - CALL]
        else:
            operations = ((offset, op, value),)
        for _, code, operand in operations:
            if code < LOOP:
                if code < mask.bit_length():
                    raise ValueError('AYM3 registers must increase across phrase boundaries')
                mask |= 1 << code
                values.append(operand)
                continue
            # Only WAIT advances time. A FRAME already accounts for the first slot.
            if not frames and mask & 0x7bf != 0x7bf:
                raise ValueError('first AYM3 slot fails to initialize voices')
            count = code - STOP
            frames += count
            if frames > MAX_FRAMES:
                raise ValueError('unreasonable AYM3 duration')
            if mask:
                commands.append(b'\x80' + mask.to_bytes(2, 'little') + values)
                mask = 0
                values.clear()
                count -= 1
            if count:
                commands.append(bytes((count,)))
    if mask or not frames:
        raise ValueError('AYM3 track must end with a WAIT')
    if loop is not None and (loop_index is None or loop_index == len(commands)):
        raise ValueError('AYM3 loop must address a timed slot in the main stream')
    return RegisterStream(tuple(commands), clock, loop_index)


def read_bank(data: bytes) -> Bank:
    """Validate all regions, including unreferenced phrases, before returning."""
    if len(data) < HEADER.size:
        raise ValueError('truncated AYM3 header')
    magic, version, fps, t, p, length, reserved, clock = HEADER.unpack_from(data)
    if (magic != b'AYM3' or version != 1 or fps != FPS or not t or p > MAX_PHRASES
            or length != len(data) or reserved or not clock):
        raise ValueError('invalid AYM3 header')
    directory_end = HEADER.size + 4 * t + 2 * p
    if directory_end >= length:
        raise ValueError('truncated AYM3 directory')
    directory = struct.unpack_from(f'<{2*t+p}H', data, HEADER.size)
    starts = directory[:2*t:2] + directory[2*t:] + (length,)
    if starts[0] != directory_end or any(a >= b for a, b in zip(starts, starts[1:])):
        raise ValueError('invalid AYM3 region offsets')
    blocks = tuple(bytes(data[a:b]) for a, b in zip(starts, starts[1:]))
    streams, bodies = blocks[:t], blocks[t:]
    loops = tuple(addr - start if addr else None
                  for start, addr in zip(starts, directory[1:2*t:2]))
    phrases = [tuple(_operations(body, RETURN)) for body in bodies]
    tracks = []
    for i, (stream, loop) in enumerate(zip(streams, loops), 1):
        try:
            tracks.append(_decode_track(stream, loop, phrases, clock))
        except ValueError as exc:
            raise ValueError(f'AYM3 track {i}: {exc}') from exc
    return Bank(tuple(tracks), streams, loops, bodies)


def decode_aym3(data: bytes) -> tuple[RegisterStream, ...]:
    return read_bank(data).tracks


def _track_parts(trace):
    """Keep intro and loop as separate command sequences throughout packing."""
    if trace.loop_index is not None and not 0 <= trace.loop_index < len(trace.commands):
        raise ValueError('invalid loop index')
    loop = trace.loop_frame
    before, after = [], []
    part = before
    wait = 0

    def flush():
        nonlocal wait
        while wait:
            count = min(wait, MAX_WAIT)
            part.append(bytes((STOP + count,)))
            wait -= count

    for frame, writes in enumerate(trace.slots()):
        if frame >= MAX_FRAMES:
            raise ValueError('unreasonable AY duration')
        if writes or frame == loop:
            flush()
            if frame == loop:
                part = after
            part.extend(bytes(pair) for pair in writes)
        wait += 1
    flush()
    return tuple(before), tuple(after)


def _saving(length, count):
    return count * (length - 1) - length - 3


def _best_phrase(parts):
    # Sort bounded suffixes of whole commands. Every repeated prefix occupies
    # a contiguous range. For a fixed range only the longest prefix can win.
    suffixes = []
    for part in parts:
        end = len(part)
        for i in range(end - 1, -1, -1):
            if part[i][0] >= CALL:
                end = i
            else:
                suffixes.append(part[i:min(end, i + SEARCH_LIMIT)])
    suffixes.sort()
    best = (0, ())
    stack = []  # (shared prefix length in commands, first suffix index)
    previous = ()
    suffixes.append(())  # close all remaining ranges
    for i, current in enumerate(suffixes):
        common = 0
        for a, b in zip(previous, current):
            if a != b:
                break
            common += 1
        start = i - 1
        while stack and stack[-1][0] > common:
            depth, start = stack.pop()
            phrase = previous[:depth]
            gain = _saving(sum(map(len, phrase)), i - start)
            if gain > 0:
                best = max(best, (gain, phrase))
        if common and (not stack or stack[-1][0] < common):
            stack.append((common, start))
        previous = current
    return best[1]


def _compress(parts, limit):
    bodies = []
    for index in range(limit):
        phrase = _best_phrase(parts)
        if not phrase:
            break
        updated = []
        count = 0
        token = bytes((CALL + index,))
        for part in parts:
            result = []
            i = 0
            while i < len(part):
                if part[i:i + len(phrase)] == phrase:
                    result.append(token)
                    i += len(phrase)
                    count += 1
                else:
                    result.append(part[i])
                    i += 1
            updated.append(tuple(result))
        body = b''.join(phrase)
        if _saving(len(body), count) <= 0:
            break
        parts = updated
        bodies.append(body + bytes((RETURN,)))
    return [b''.join(part) for part in parts], bodies


def _verify(index, source, decoded):
    if source.clock != decoded.clock or source.loop_frame != decoded.loop_frame:
        raise ValueError(f'AYM3 track {index}: clock or loop frame mismatch')
    for frame, (expected, actual) in enumerate(zip_longest(source.slots(), decoded.slots())):
        if expected != actual:
            diff = next(((a, b) for a, b in zip_longest(expected or (), actual or ()) if a != b),
                        (expected, actual))
            raise ValueError(f'AYM3 track {index}, frame {frame}: expected {diff[0]}, got {diff[1]}')


def encode_aym3(tracks, *, max_phrases=MAX_PHRASES) -> bytes:
    """Build and independently verify one bank from ordered RegisterStreams."""
    tracks = tuple(tracks)
    if not 1 <= len(tracks) <= 255:
        raise ValueError('AYM3 requires 1..255 tracks')
    if type(max_phrases) is not int or not 0 <= max_phrases <= MAX_PHRASES:
        raise ValueError('max_phrases must be an integer in 0..128')
    clock = tracks[0].clock
    parts = []
    for i, trace in enumerate(tracks, 1):
        if type(trace.clock) is not int or not 0 < trace.clock <= 0xffffffff or trace.clock != clock:
            raise ValueError(f'AYM3 track {i}: invalid or mismatched clock')
        parts.extend(_track_parts(trace))
    parts, phrases = _compress(parts, max_phrases)
    cursor = HEADER.size + 4 * len(tracks) + 2 * len(phrases)
    directory, streams = [], []
    for trace, intro, rest in zip(tracks, parts[::2], parts[1::2]):
        loop = 0 if trace.loop_index is None else cursor + len(intro)
        directory.extend((cursor, loop))
        stream = intro + rest + bytes((LOOP if loop else STOP,))
        streams.append(stream)
        cursor += len(stream)
    for body in phrases:
        directory.append(cursor)
        cursor += len(body)
    if cursor > 65535:
        raise ValueError('AYM3 bank exceeds 65535 bytes')
    header = HEADER.pack(b'AYM3', 1, FPS, len(tracks), len(phrases), cursor, 0, clock)
    blob = header + struct.pack(f'<{len(directory)}H', *directory) + b''.join(streams + phrases)
    for i, (source, decoded) in enumerate(zip(tracks, decode_aym3(blob), strict=True), 1):
        _verify(i, source, decoded)
    return blob
