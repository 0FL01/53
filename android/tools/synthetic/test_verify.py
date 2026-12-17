import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

if __package__:
    from . import verify
else:
    import verify


# Fixed on-air vectors, independent of the decoder and its CRC implementation.
A = '890000001021'  # seq 0, payload 1
B = '890000052233'  # seq 0, payload 42
C = '890010052327'  # seq 1, payload 42


def samples(symbols):
    return [int(symbol) for symbol in symbols for _ in range(12)]


def trace(payloads, bins, epoch=1, clock=0):
    # T then R, despite overlapping clock ranges and batched pulls.
    return ''.join(f'T,{epoch},{clock + 1440 * seq},{seq},{payload}\n'
                   for seq, payload in enumerate(payloads)) + ''.join(
        f'R,{epoch},{clock + 40 * (i // 4)},{value}\n' for i, value in enumerate(bins)
    )


def cli(moto, oneplus):
    output = io.StringIO()
    with patch('builtins.open', side_effect=[io.StringIO(moto), io.StringIO(oneplus)]), \
            redirect_stdout(output):
        code = verify.main(['moto.csv', 'oneplus.csv'])
    return code, json.loads(output.getvalue())


class DecodeTests(unittest.TestCase):
    def test_exact_boundaries_and_field_widths(self):
        bins = samples('890000000000894722322037897777777632')
        self.assertEqual(list(verify.decode(bins)), [(0, 0), (314, 1234), (511, 4095)])

    def test_phase_shift_plc_and_resync(self):
        bins = samples(A)
        bins[4:8] = [-1] * 4
        bins[16:19] = [8] * 3
        bins[72:72] = [bins[71]] * 3
        for lead in range(13):
            shifted = [-1] * lead + bins + [-1] * 7 + samples(C)
            self.assertEqual(list(verify.decode(shifted)), [(0, 1), (1, 42)])

    def test_strict_majority_counts_erasures(self):
        for symbol in range(12):
            bins = samples(B)
            i = symbol * 12 + 3
            bins[i:i + 5] = [-1] * 5
            self.assertEqual(list(verify.decode(bins)), [(0, 42)])
            bins[i + 5] = -1
            self.assertEqual(list(verify.decode(bins)), [])

    def test_ambiguous_phase_not_resolved_by_crc(self):
        bins = samples(A) + [-1] * 2
        bins[:2] = bins[12:14] = [-1, -1]  # equally strong sync at offsets 0..2
        bins[31:38] = [1] * 7  # shifted first octal digit changes; only offset 0 passes CRC
        self.assertEqual(list(verify.decode(bins)), [])

    def test_reject_silence_reordered_corrupt_and_partial(self):
        for bins in ([-1] * 300, [0] * 300, samples(A)[::-1], samples(A[:-1]),
                     samples('890000002021'), samples(B[:-1] + '4'), samples(A[1:])):
            self.assertEqual(list(verify.decode(bins)), [])


class TraceTests(unittest.TestCase):
    def test_both_directions_all_started_and_wrong_control(self):
        moto = trace([1, 42, 3, 4], samples(B), clock=9876543)
        oneplus = trace([42], samples(C + C + B + A[:4]))
        code, result = cli(moto, oneplus)
        self.assertEqual(code, 1)  # mixed trace: no stronger evidence than self-loop
        self.assertEqual(result['moto_to_oneplus'], {
            'transmitted': 4, 'decoded': 3, 'matched': 1, 'duplicates': 1,
            'false_matches': 1, 'missing': 3, 'largest_consecutive_missing': 2,
            'match_ratio': 0.25, 'missing_ratio': 0.75,
        })
        self.assertEqual(result['oneplus_to_moto']['match_ratio'], 1)
        self.assertEqual(result['wrong_control']['moto']['matched'], 0)
        self.assertEqual(result['wrong_control']['oneplus']['matched'], 1)

    def test_epoch_isolation_seq_reset_and_missing_whole_epoch(self):
        moto = trace([1, 42], samples(B), 0) + trace([42], samples(A[:6]), 7)
        oneplus = trace([42], samples(A), 0) + trace([1], samples(A), 7)
        oneplus += trace([1, 2, 3], samples(A[6:]), 9)
        code, result = cli(moto, oneplus)
        self.assertEqual(code, 1)  # mixed trace: no stronger evidence than self-loop
        forward = result['moto_to_oneplus']
        self.assertEqual(forward['matched'], 1)
        self.assertEqual(forward['false_matches'], 1)
        self.assertEqual(forward['largest_consecutive_missing'], 1)
        reverse = result['oneplus_to_moto']
        self.assertEqual(reverse['transmitted'], 5)
        self.assertEqual(reverse['missing'], 4)
        self.assertEqual(reverse['largest_consecutive_missing'], 3)

    def test_no_stitching_across_epoch_boundary(self):
        rows = trace([1], samples(A[:6])) + trace([1], samples(A[6:]), 2)
        self.assertEqual(verify.parse(io.StringIO(rows)).decoded, [])

    def test_one_way_and_self_loop_fail(self):
        for bins in ([-1] * 144, samples(A)):
            code, result = cli(trace([1], bins), trace([42], samples(A)))
            self.assertEqual(code, 1)
            self.assertEqual(result['oneplus_to_moto']['matched'], 0)
        code, result = cli(trace([1], samples(A)), trace([42], samples(B)))
        self.assertEqual(code, 1)
        for control in result['wrong_control'].values():
            self.assertEqual(control['matched'], 1)

    def test_unambiguous_duplex(self):
        code, result = cli(trace([1], samples(B)), trace([42], samples(A)))
        self.assertEqual(code, 0)
        self.assertEqual(result['moto_to_oneplus']['matched'], 1)

    def test_self_loop_shared_payload_is_not_directional_proof(self):
        # Both endpoints coincidentally transmit the same (epoch,seq,payload).
        code, result = cli(trace([1], samples(A)), trace([1], samples(A)))
        self.assertEqual(code, 1)
        self.assertEqual(result['moto_to_oneplus']['matched'], 1)

    def test_invalid_trace_fails_as_json(self):
        valid = trace([1], [0, -1, 9])
        for bad in ('', 'T,1,1,1,3', 'T,-1,1,0,1', 'T,1,1,0,4096', 'T,1,1,0,-1',
                    'T,1,2,0,2\nT,1,1,1,3', valid + 'T,1,2,1,3', valid + valid,
                    valid + 'R,1,1,-2', valid + 'R,1,1,10', valid + 'R,1,1,1,0',
                    valid + 'R,1,1,2\nR,1,0,2', valid + 'R,1,0,0.5',
                    valid + 'R,2,1,2\nR,1,2,1', valid + 'X,1,2,3'):
            with self.subTest(bad=bad):
                code, result = cli(valid, bad)
                self.assertEqual(code, 2)
                self.assertIn('error', result)


if __name__ == '__main__':
    unittest.main()
