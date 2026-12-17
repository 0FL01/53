import json
import zipfile
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import pair, endurance
else:
    import pair
    import endurance


class CollectTests(unittest.TestCase):
    def test_refuse_ordinary_gate_even_when_installed_hashes_would_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / 'target.apk'
            with zipfile.ZipFile(apk, 'w') as archive:
                archive.writestr('classes.dex', b'Lorg/dmsg/client/CallAudio;')
                archive.writestr('assets/note', b'Lorg/dmsg/client/SyntheticAudio;')
            with self.assertRaisesRegex(ValueError, 'synthetic'):
                pair.check_target(apk)

    def test_empty_epoch_preserves_later_data_without_granting_endurance(self):
        files = {'synthetic-1.csv': b'', 'synthetic-2.csv': b'T,2,10,0,42\n',
                 'synthetic-profile.csv': b'ms,phase\n10,ACTIVE\n'}
        phone = pair.Phone.__new__(pair.Phone)
        phone.files = lambda: list(files)
        phone.read = lambda *args: files[Path(args[-1]).name]
        phone.adb, phone.ssh, phone.hashes = ['adb'], None, ['a', 'b']
        with tempfile.TemporaryDirectory() as tmp, patch.object(pair.subprocess, 'Popen') as popen, \
                patch('builtins.print'):
            phone.out = Path(tmp)
            proc = popen.return_value.__enter__.return_value
            proc.returncode = 0
            proc.stdout = ['INSTRUMENTATION_STATUS_CODE: 1', 'INSTRUMENTATION_STATUS_CODE: 0',
                           'OK (1 test)', 'INSTRUMENTATION_CODE: -1']
            self.assertFalse(phone.run('Outgoing', 615))
            receipt = json.loads((phone.out / 'receipt.json').read_text())
            self.assertTrue(endurance.framework(receipt))
            self.assertEqual(receipt['empty_epochs'], [1])
            self.assertEqual((phone.out / 'signal.csv').read_bytes(), files['synthetic-2.csv'])
            self.assertEqual((phone.out / 'profile.csv').read_bytes(), files['synthetic-profile.csv'])
            with self.assertRaisesRegex(ValueError, 'empty epoch'):
                endurance.read_phone(phone.out)
