"""Blindly decode synthetic call traces, then score both links and self controls.

Usage: python3 verify.py moto.csv oneplus.csv
Exit 0 requires directional evidence stronger than self loops, not endurance.
"""

import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field


SYMBOL = 12  # 10 ms observations, including erasures
FRAME = 12 * SYMBOL


def crc9(word):
    crc = 0
    for shift in range(20, -1, -1):
        feedback = (crc >> 8) ^ ((word >> shift) & 1)
        crc = (crc << 1) & 511
        if feedback:
            crc ^= 0x11
    return crc


def _body(bins, start):
    if start + FRAME > len(bins):
        return None
    bits = 0
    for i in range(start + 2 * SYMBOL, start + FRAME, SYMBOL):
        digit, votes = Counter(bins[i:i + SYMBOL]).most_common(1)[0]
        if votes <= SYMBOL // 2 or not 0 <= digit <= 7:
            return None
        bits = (bits << 3) | digit
    return bits


def _sync_groups(bins):
    # Adjacent alignments of one 8/9 preamble are not separate frames.
    candidates = []
    for i in range(len(bins) - 2 * SYMBOL + 1):
        a = bins[i:i + SYMBOL].count(8)
        b = bins[i + SYMBOL:i + 2 * SYMBOL].count(9)
        if min(a, b) <= SYMBOL // 2:
            continue
        if candidates and i - candidates[0][0] >= SYMBOL:
            yield candidates
            candidates = []
        candidates.append((i, a + b))
    if candidates:
        yield candidates


def _frames(bins):
    """Yield (first bin, seq, payload) from one epoch, without transmitter input."""
    for group in _sync_groups(bins):
        # Lock to the strongest sync alone. Tied phases must agree before CRC.
        best = max(strength for _, strength in group)
        starts = [i for i, strength in group if strength == best]
        bodies = {_body(bins, i) for i in starts}
        if len(bodies) != 1 or None in bodies:
            continue
        bits = bodies.pop()
        word = bits >> 9
        if crc9(word) == (bits & 511):
            yield starts[0], word >> 12, word & 4095


def decode(bins):
    return ((seq, payload) for _, seq, payload in _frames(bins))


@dataclass
class Trace:
    sent: list
    decoded: list
    tx_ms: list
    rx_ms: list
    decoded_ms: list
    epochs: set
    muted_batches: int | None = None
    completed_ms: list = field(default_factory=list)


def parse(lines):
    """Validate grouped T then R rows. The two clocks may overlap or repeat."""
    sent, received = [], {}
    tx_ms, rx_ms = [], {}
    muted = {}
    current = None
    for line_no, line in enumerate(lines, 1):
        fields = line.rstrip('\r\n').split(',')
        kind = fields[0]
        if len(fields) != {'T': 5, 'R': 4, 'M': 3}.get(kind) or not all(
            re.fullmatch(r'-?[0-9]+', field) for field in fields[1:]
        ):
            raise ValueError(f'line {line_no}: malformed trace row')
        epoch = int(fields[1])
        if epoch in muted:
            raise ValueError(f'line {line_no}: row after epoch footer')
        if kind == 'M':
            if epoch != current or int(fields[2]) < 0:
                raise ValueError(f'line {line_no}: invalid mute counter')
            muted[epoch] = int(fields[2])
            continue
        ms, value, *rest = map(int, fields[2:])
        if epoch != current:
            if epoch < 0 or epoch in received:
                raise ValueError(f'line {line_no}: invalid or reopened epoch')
            current = epoch
            received[epoch] = []
            rx_ms[epoch] = []
            next_seq = 0
            last_ms = {'T': 0, 'R': 0}
        if ms < last_ms[kind]:
            raise ValueError(f'line {line_no}: invalid or decreasing timestamp')
        last_ms[kind] = ms
        if kind == 'T':
            payload = rest[0]
            if received[epoch] or value != next_seq or value > 511 or not 0 <= payload <= 4095:
                raise ValueError(f'line {line_no}: invalid or out-of-order transmission')
            sent.append((epoch, value, payload))
            tx_ms.append(ms)
            next_seq += 1
        elif -1 <= value <= 9:
            received[epoch].append(value)
            rx_ms[epoch].append(ms)
        else:
            raise ValueError(f'line {line_no}: invalid bin')
    if not sent:
        raise ValueError('no transmissions')
    decoded, decoded_ms, completed_ms = [], [], []
    for epoch, bins in received.items():
        for start, seq, payload in _frames(bins):
            decoded.append((epoch, seq, payload))
            decoded_ms.append(rx_ms[epoch][start])
            completed_ms.append(rx_ms[epoch][start + FRAME - 1])
    return Trace(sent, decoded, tx_ms, [t for times in rx_ms.values() for t in times],
                 decoded_ms, set(received), sum(muted.values()) if muted.keys() == received.keys() else None,
                 completed_ms)


def evidence(source, sink):
    # A same-epoch, same-sequence random collision cannot identify the sender.
    received = set(sink.decoded)
    peer, own = set(source.sent), set(sink.sent)
    return (received & peer) - own, (received & own) - peer


def score(sent, decoded):
    """Count each distinct decoded key once; loss runs restart at each epoch."""
    seen = set(decoded)
    matched = longest = run = 0
    epoch = None
    for frame in sent:
        if frame[0] != epoch:
            epoch, run = frame[0], 0
        if frame in seen:
            matched += 1
            run = 0
        else:
            run += 1
            longest = max(longest, run)
    total = len(sent)
    return {
        'transmitted': total,
        'decoded': len(decoded),
        'matched': matched,
        'duplicates': len(decoded) - len(seen),
        'false_matches': len(seen) - matched,
        'missing': total - matched,
        'largest_consecutive_missing': longest,
        'match_ratio': matched / total,
        'missing_ratio': (total - matched) / total,
    }


def main(argv):
    if len(argv) != 2:
        print(json.dumps({'error': 'usage: verify.py moto.csv oneplus.csv'}))
        return 2
    traces = []
    for phone, path in zip(('moto', 'oneplus'), argv):
        try:
            with open(path, encoding='ascii') as stream:
                traces.append(parse(stream))
        except (ValueError, OSError) as exc:
            print(json.dumps({'error': f'{phone}: {exc}'}))
            return 2
    moto, oneplus = traces
    forward = score(moto.sent, oneplus.decoded)
    reverse = score(oneplus.sent, moto.decoded)
    print(json.dumps({
        'moto_to_oneplus': forward,
        'oneplus_to_moto': reverse,
        'wrong_control': {
            'moto': score(moto.sent, moto.decoded),
            'oneplus': score(oneplus.sent, oneplus.decoded),
        },
    }, indent=2))
    for source, sink in (traces, traces[::-1]):
        peer, own = evidence(source, sink)
        if len(peer) <= len(own):
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
