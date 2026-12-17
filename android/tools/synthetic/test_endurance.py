from itertools import product
import unittest

if __package__:
    from . import endurance, verify
else:
    import endurance
    import verify


class EnduranceTests(unittest.TestCase):
    def test_plc_burst_bounds_over_every_order_inside_samples(self):
        # Exhaust every 8-decision trace and group by the counters a poller sees.
        cases = {}
        for trace in product('DP', repeat=8):
            batches = (trace[:2], trace[2:5], (), trace[5:])
            counts = tuple((b.count('D'), b.count('P')) for b in batches)
            peak = max(map(len, ''.join(trace).split('D')))
            cases.setdefault(counts, []).append(peak)
        for counts, peaks in cases.items():
            self.assertEqual(endurance.plc_burst_bounds(counts),
                             dict(lower=min(peaks), upper=max(peaks)), counts)
        with self.assertRaises(ValueError):
            endurance.plc_burst_bounds([(3, 0), (1, -1)])

    def test_listener_status_or_shell_exit_alone_not_enough(self):
        good = dict(codes=[1, 0, 0], ok=True, final=-1, adb=0)
        self.assertTrue(endurance.framework(good))
        for change in (dict(codes=[]), dict(codes=[0]), dict(codes=[1]), dict(codes=[1, -2, 0]),
                       dict(ok=False), dict(final=0), dict(adb=1)):
            self.assertFalse(endurance.framework(good | change))

    def test_windows_include_start_middle_and_trailing_interval(self):
        result = endurance.windows([60000, 115000], [70000, 90000, 104999])
        self.assertEqual(result['full'], 5)
        self.assertEqual(result['empty_at_ms'], [0, 20000, 45000])
        self.assertEqual(result['max_match_gap_ms'], 20000)

    def test_coverage_requires_unique_evidence_at_both_ends(self):
        frames = [(1, i, 53) for i in range(30)]
        local = [(1, i, 42 if i != 10 else 53) for i in range(30)]
        a = verify.Trace(frames, [], list(range(0, 30000, 1000)), [], [], {1})
        b = verify.Trace(local, frames[:11] + frames[20:], [], [123, 29123],
                         [123 + t for t in a.tx_ms[:11] + a.tx_ms[20:]], {1})
        result = endurance.direction(a, b)
        self.assertEqual(result['matched'], 21)
        self.assertEqual(result['peer_only'], 20)
        self.assertEqual(result['rx']['empty_at_ms'], [10000])
        self.assertEqual(result['tx']['empty_at_ms'], [10000])

    def test_opposite_delays_cancel_clock_offset_and_use_only_common_evidence(self):
        a = [(1, i, 41) for i in range(3)]
        b = [(1, 0, 42), a[1], (1, 2, 42)]
        # B starts 30 ms later on a clock offset by 1,000,000 ms.
        first = verify.Trace(a, b, [100, 1540, 2980], [], [380, 2000, 3300], {1})
        second = verify.Trace(b, a[:2], [1000130, 1001570, 1003010], [], [1000300, 1001900], {1})
        # Exclude seq1 (collision) and seq2 (one-way). Only 200+250 ms remains.
        self.assertEqual(endurance.paired_delay(first, second),
                         dict(count=1, ms=dict(p50=450, p95=450, peak=450)))

    def test_stalled_tail_before_recovery_is_not_lost_or_joined_to_new_epoch(self):
        rows = [dict(phase='ACTIVE', epoch='1', ms='100', decoded_packets='897'),
                dict(phase='ACTIVE', epoch='1', ms='1300', decoded_packets='897'),
                dict(phase='RECONNECTING', epoch='2', ms='1400', decoded_packets=''),
                dict(phase='ACTIVE', epoch='2', ms='5000', decoded_packets='1'),
                dict(phase='ACTIVE', epoch='2', ms='5100', decoded_packets='2')]
        segments = endurance.segments(rows)
        self.assertEqual([(r['epoch'], r['max_decode_progress_ms']) for r in segments],
                         [(1, 1200), (2, 100)])

    def test_end_erasures_cannot_inflate_proven_signal_duration(self):
        link = endurance.windows([0, 602000], range(9000, 599000, 9000))
        self.assertGreater(link['minimum'], 0)
        self.assertEqual(link['peer_span_ms'], 585000)

    def test_sampling_can_hide_second_of_no_decode(self):
        rows = [dict(phase='ACTIVE', epoch='1', ms=str(t), decoded_packets=str(n))
                for t, n in [(0, 9), (100, 10), (200, 11), (300, 11), (1000, 11),
                             (1199, 12), (1299, 13)]]
        segment, = endurance.segments(rows)
        self.assertEqual(segment['max_decode_progress_ms'], 999)
        self.assertEqual(segment['decode_gap_bound_ms'], 1200)

    def test_separate_ten_minute_directions_must_overlap_on_each_phone(self):
        tx = endurance.windows([0, 615080], range(0, 607681, 1440))
        rx = endurance.windows([0, 615080], range(8840, 615081, 1440))
        self.assertGreater(min(tx['peer_span_ms'], rx['peer_span_ms']), 600000)
        self.assertEqual(endurance.overlap_ms(tx, rx), 598840)
        self.assertEqual(endurance.overlap_ms(tx, endurance.windows([0, 615080], [])), 0)

    def test_duplex_must_overlap_profile_on_same_timebase(self):
        tx = dict(first_ms=4320, last_ms=604800)
        rx = dict(first_ms=4480, last_ms=604960)
        self.assertEqual(endurance.overlap_ms(tx, rx, dict(first_ms=200, last_ms=604200)), 599720)

    def test_local_duplex_windows_can_overlap_for_less_than_ten_minutes(self):
        # B's origin differs by 1,000,000 ms. Even ignoring completion time,
        # A's 600480 ms window starts 520 ms before B's 600480 ms window.
        a = dict(first_ms=8640, last_ms=609120)
        b = dict(first_ms=1009160, last_ms=1609640)
        frames = [(1, i, 42) for i in range(430)]
        other = [(1, i, 53) for i in range(430)]
        tx = [1440*i for i in range(430)]
        one = verify.Trace(frames, other, tx, [], [t+240 for t in tx], {1},
                           completed_ms=[t+1670 for t in tx])
        two = verify.Trace(other, frames, [t+1000000 for t in tx], [],
                           [t+1000520 for t in tx], {1}, completed_ms=[t+1001950 for t in tx])
        self.assertLess(endurance.common_ms(one, two, a, b), 600000)
        self.assertGreater(endurance.common_ms(one, two, a, b | dict(first_ms=1000010, last_ms=1614990)), 600000)

    def test_mute_evidence_is_mandatory_even_for_a_single_batch(self):
        trace = ['T,1,1,0,45', 'R,1,2,2']
        self.assertIsNone(verify.parse(trace).muted_batches)
        self.assertEqual(verify.parse(trace + ['M,1,1']).muted_batches, 1)
        self.assertEqual(verify.parse(trace + ['M,1,0']).muted_batches, 0)
        with self.assertRaises(ValueError):
            verify.parse(trace + ['M,1,1', 'M,1,0'])

    def test_duration_and_final_stall(self):
        good = dict(framework=True, muted_batches=0, duplex_ms=600000, active_ms=600000, tx_span_ms=601000, rx_span_ms=602000,
                    max_decode_progress_ms=700, decode_gap_bound_ms=900, queue=640)
        windows = dict(minimum=1, peer_span_ms=600000)
        link = dict(tx=windows, rx=windows, peer_only=61, self_only=0, duplicates=0)
        self.assertTrue(endurance.qualifies(good, link))
        for mute in (1, None):
            self.assertFalse(endurance.qualifies(good | dict(muted_batches=mute), link))
        for k in ('active_ms', 'tx_span_ms', 'rx_span_ms', 'duplex_ms'):
            self.assertFalse(endurance.qualifies(good | {k: 599999}, link))
        for k in ('rx', 'tx'):
            self.assertFalse(endurance.qualifies(good, link | {k: windows | dict(minimum=0)}))
            self.assertFalse(endurance.qualifies(good, link | {k: windows | dict(peer_span_ms=599999)}))
        self.assertFalse(endurance.qualifies(good | dict(decode_gap_bound_ms=1000), link))
        self.assertFalse(endurance.qualifies(good, link | dict(duplicates=1)))


if __name__ == '__main__':
    unittest.main()
