"""Check one complete pair run, including both framework receipts and payloads."""
import csv
import json
from itertools import groupby
from pathlib import Path
import sys

if __package__:
    from . import verify
else:
    import verify


MIN_MS = 600_000
WINDOW_MS = 10_000


def gaps(values):
    return max((b - a for a, b in zip(values, values[1:])), default=0)


def summary(values):
    if not values:
        return None
    ordered = sorted(values)
    return dict(p50=ordered[len(values)//2], p95=ordered[(len(values)*95-1)//100], peak=ordered[-1])


def segments(rows):
    """Include a stalled tail up to the last ACTIVE observation, even on failure."""
    result = []
    for (phase, epoch), group in groupby(rows, lambda r: (r['phase'], r['epoch'])):
        if phase != 'ACTIVE':
            continue
        progress = []
        # A counter increase happened after the previous row began and
        # before the following one began. The last row has no successor:
        # count the entire tail up to its start, without using that increase.
        previous = lower = pending = None
        bound = 0
        last = -1
        for row in group:
            end = int(row['ms'])
            if previous is not None and end < previous:
                raise ValueError('non-monotone observation')
            if pending is not None:
                bound = max(bound, end - lower)
                lower, pending = pending, None
            if not row['decoded_packets']:
                continue
            n = int(row['decoded_packets'])
            if n < last:
                raise ValueError('decode counter reset')
            if n > last:
                progress.append(end)
                if previous is None:
                    lower = end
                else:
                    pending = previous
            last, previous = n, end
        if not progress:
            raise ValueError('no decode observations in ACTIVE')
        result.append(dict(epoch=int(epoch), active_ms=end-progress[0],
                           max_decode_progress_ms=gaps(progress + [end]),
                           decode_gap_bound_ms=max(bound, end - lower) + 1))
    return result


def plc_burst_bounds(batches):
    """Tight bounds on the longest PLC run given unordered decode/PLC deltas."""
    upper = tail = 0
    for decoded, plc in batches:
        if min(decoded, plc) < 0:
            raise ValueError('counter reset in PLC observations')
        # Put PLC first to extend the previous suffix, or last to start a new one.
        upper = max(upper, tail + plc)
        tail = plc if decoded else tail + plc

    def possible(limit):
        # Fill runs before each decode first: the shortest feasible suffix
        # leaves the most room for the next sample. No order is assumed.
        suffix = 0
        for decoded, plc in batches:
            suffix = max(0, suffix + plc - decoded * limit)
            if suffix > limit:
                return False
        return True

    low, high = 0, upper
    while low < high:
        mid = (low + high) // 2
        if possible(mid):
            high = mid
        else:
            low = mid + 1
    return dict(lower=low, upper=upper)


def profile(rows, interval):
    active = [r for r in rows if r['phase'] == 'ACTIVE' and r['decoded_packets']]
    if not active:
        raise ValueError('no active samples')
    times = [int(r['ms']) for r in active]

    def numbers(key):
        return [int(r[key]) for r in active if r[key]]

    counters = ('encoded_packets decoded_packets received_rtp_packets plc_slots late_packets '
                'future_rejected_packets skipped_playout_slots dropped_capture expired_render_samples '
                'window_blocked_packets max_feedback_cycle_ms under queue').split()
    result = {k: max(numbers(k)) for k in counters}
    counts = [(0, 0)] + [(int(r['decoded_packets']), int(r['plc_slots'])) for r in active]
    deltas = [(d - prev_d, p - prev_p) for (prev_d, prev_p), (d, p) in zip(counts, counts[1:])]
    slots = result['plc_slots'] + result['decoded_packets']
    result.update(counter_scope='ACTIVE observations, not teardown',
                  plc_burst_slots=plc_burst_bounds(deltas),
                  plc_ratio=result['plc_slots'] / slots if slots else None,
                  active_ms=times[-1]-times[0], max_sample_ms=gaps(times),
                  max_decode_progress_ms=interval['max_decode_progress_ms'],
                  decode_gap_bound_ms=interval['decode_gap_bound_ms'],
                  rtt_us=summary(numbers('rtt_us')), rtt2_us=summary(numbers('rtt2_us')),
                  clock_healthy_seen=any(r['healthy'] == 'true' for r in active))
    return result


def framework(receipt):
    codes = receipt['codes']
    return (receipt['ok'] and receipt['final'] == -1 and receipt['adb'] == 0
            and 1 in codes and min(codes) >= 0 and codes[-1] == 0)


def read_phone(path):
    receipt = json.loads((path / 'receipt.json').read_text())
    if receipt.get('empty_epochs'):
        raise ValueError(f'{path}: empty epoch(s) {receipt["empty_epochs"]}')
    with (path / 'profile.csv').open() as f:
        rows = list(csv.DictReader(f))
    with (path / 'signal.csv').open() as f:
        trace = verify.parse(f)
    intervals = segments(rows)
    if not trace.rx_ms:
        raise ValueError(f'{path}: missing reception')
    if len(intervals) != 1 or trace.epochs != {intervals[0]['epoch']}:
        return receipt, dict(framework=framework(receipt), interrupted=intervals), trace
    tx, rx = trace.tx_ms, trace.rx_ms
    p = profile(rows, intervals[0])
    active = [r for r in rows if r['phase'] == 'ACTIVE' and r['decoded_packets']]
    # Old traces without monotonic clock stamps remain useful for diagnostics only.
    if all(r.get('nano_ms') for r in active):
        p['observed'] = dict(first_ms=int(active[0]['nano_ms']), last_ms=int(active[-1]['nano_ms']))
    p.update(framework=framework(receipt), muted_batches=trace.muted_batches, epoch=intervals[0]['epoch'], tx_span_ms=tx[-1]-tx[0],
             rx_span_ms=rx[-1]-rx[0], max_pull_bin_gap_ms=gaps(rx), rx_bins=len(rx),
             wrong_control=verify.score(trace.sent, trace.decoded)['matched'])
    return receipt, p, trace


def windows(times, hits):
    # Local time only. Anchor before the first match; also test the last full
    # window ending at the last observation rather than discarding the tail.
    start, end = times[0], times[-1]
    full = (end - start) // WINDOW_MS
    starts = [start + i * WINDOW_MS for i in range(full)]
    if full and starts[-1] != end - WINDOW_MS:
        starts.append(end - WINDOW_MS)
    counts = [sum(t <= h < t + WINDOW_MS for h in hits) for t in starts]
    return dict(full=full, minimum=min(counts, default=0),
                empty_at_ms=[t-start for t, n in zip(starts, counts) if not n],
                first_ms=hits[0] if hits else None, last_ms=hits[-1] if hits else None,
                peer_span_ms=hits[-1]-hits[0] if hits else 0,
                max_match_gap_ms=gaps([start, *hits, end]))


def intersection(*intervals):
    # All observations must be on the SAME phone's nanoTime scale.
    if any(not i or i['first_ms'] is None for i in intervals):
        return None
    return dict(first_ms=max(i['first_ms'] for i in intervals),
                last_ms=min(i['last_ms'] for i in intervals))


def overlap_ms(*intervals):
    span = intersection(*intervals)
    return max(0, span['last_ms'] - span['first_ms']) if span else 0


def common_ms(a, b, local, remote):
    # Causal bounds in A's timebase; no assumption of synchronized clock origins.
    if not local or not remote:
        return 0

    def pairs(src, dst):
        keys, _ = verify.evidence(src, dst)
        starts = dict(zip(src.sent, src.tx_ms))
        for key, end in zip(dst.decoded, dst.completed_ms, strict=True):
            if key in keys:
                yield starts[key], end

    # A cannot finish receiving B's block before B started it. Conversely
    # A must have started a block before B finished receiving it. Use strict
    # comparisons on B and subtract one ms on A for timestamp truncation.
    start = min((rx for tx, rx in pairs(b, a) if tx > remote['first_ms']), default=None)
    end = max((tx for tx, rx in pairs(a, b) if rx < remote['last_ms']), default=None)
    if start is None or end is None:
        return 0
    return max(0, overlap_ms(local, dict(first_ms=start, last_ms=end)) - 1)


def direction(source, sink):
    result = verify.score(source.sent, sink.decoded)
    peer, own = verify.evidence(source, sink)
    tx = [t for t, frame in zip(source.tx_ms, source.sent) if frame in peer]
    rx = [t for t, frame in zip(sink.decoded_ms, sink.decoded) if frame in peer]
    result.update(peer_only=len(peer), self_only=len(own),
                  tx=windows(source.tx_ms, tx), rx=windows(sink.rx_ms, rx))
    return result


def paired_delay(a, b):
    # Sum opposite TX→pull offsets for the same sequence: clock origins cancel.
    # Not a network RTT, nor an estimate for blocks lost in either direction.
    def offsets(src, dst):
        keys, _ = verify.evidence(src, dst)
        starts = dict(zip(src.sent, src.tx_ms))
        return {key[:2]: t - starts[key] for key, t in zip(dst.decoded, dst.decoded_ms) if key in keys}

    forward, reverse = offsets(a, b), offsets(b, a)
    common = forward.keys() & reverse.keys()
    return dict(count=len(common), ms=summary([forward[k] + reverse[k] for k in common]))


def qualifies(phone, link):
    return (phone['framework'] and 'interrupted' not in phone
            and phone['muted_batches'] == 0
            and min(phone[k] for k in ('active_ms', 'tx_span_ms', 'rx_span_ms', 'duplex_ms')) >= MIN_MS
            and phone['decode_gap_bound_ms'] < 1000 and phone['queue'] <= 640
            and link['peer_only'] > link['self_only'] and not link['duplicates']
            and all(link[k]['minimum'] > 0 and link[k]['peer_span_ms'] >= MIN_MS for k in ('tx', 'rx')))


def analyze(base):
    caller, moto, a = read_phone(base / 'moto')
    listener, oneplus, b = read_phone(base / 'oneplus')
    forward, reverse = direction(a, b), direction(b, a)
    left = intersection(forward['tx'], reverse['rx'], moto.get('observed'))
    right = intersection(reverse['tx'], forward['rx'], oneplus.get('observed'))
    moto['duplex_ms'] = overlap_ms(left)
    oneplus['duplex_ms'] = overlap_ms(right)
    common = common_ms(a, b, left, right)
    passed = (caller['installed'] == listener['installed'] and caller['method'] == 'Outgoing'
              and listener['method'] == 'Incoming' and listener['listener']
              and qualifies(moto, forward) and qualifies(oneplus, reverse) and common >= MIN_MS)
    return dict(endurance=passed, common_ms=common, moto=moto, oneplus=oneplus,
                moto_to_oneplus=forward, oneplus_to_moto=reverse, paired_delay=paired_delay(a, b))


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('usage: endurance.py <pair-directory>')
    try:
        report = analyze(Path(sys.argv[1]))
    except (ValueError, KeyError, OSError) as exc:
        sys.exit(f'Incomplete data: {exc}')
    print(json.dumps(report, indent=2))
    sys.exit(0 if report['endurance'] else 1)
