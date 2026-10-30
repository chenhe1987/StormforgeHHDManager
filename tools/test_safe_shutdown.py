import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from unittest.mock import patch
from dataclasses import asdict
from contextlib import nullcontext
import tempfile

from test_eject_sleep_protocol import FakeBackend
from src.core.eject_protocol import run
from src.core import safe_shutdown as safe


class SafeShutdownTests(unittest.TestCase):
    def test_success_closes_handles_without_pnp(self):
        backend = FakeBackend()
        result = asdict(run(backend, eject=False))
        self.assertTrue(safe.succeeded(result))
        self.assertFalse(backend.handles)
        self.assertNotIn('eject', backend.calls)
        self.assertTrue(backend.offline_state)

    def test_every_gate_failure_prevents_sleep(self):
        for failure in ('validate', 'open_disk', 'lock:E', 'lock:folder-mounted-volume',
                        'flush:E', 'dismount:E', 'offline', 'verify_offline', 'flush_disk'):
            with self.subTest(failure=failure):
                backend = FakeBackend(failure)
                result = asdict(run(backend, eject=False))
                self.assertFalse(safe.succeeded(result))
                self.assertNotIn('sleep', backend.calls)

    def test_uncertain_sleep_never_retries_or_remounts(self):
        backend = FakeBackend('sleep')
        result = asdict(run(backend, eject=False))
        self.assertFalse(safe.succeeded(result))
        self.assertEqual(backend.calls.count('sleep'), 1)
        self.assertNotIn('online', backend.calls)

    def test_close_failure_blocks_shutdown(self):
        backend = FakeBackend('close:disk')
        self.assertFalse(safe.succeeded(asdict(run(backend, eject=False))))

    def test_no_target_or_prior_attempt_never_inventories(self):
        for state in ({}, {'target': {'index': 3}, 'phase': 'sleep_dispatch'},
                      {'target': {'index': 3}, 'phase': 'sleep_accepted'}):
            with patch.object(safe, 'exclusive', return_value=nullcontext()), \
                 patch.object(safe, 'load_state', return_value=state), \
                 patch.object(safe, 'inventory') as inventory:
                self.assertFalse(safe.park()['ok'])
                inventory.assert_not_called()

    def test_journal_failure_prevents_sleep(self):
        backend = FakeBackend()
        def record(event, data):
            if event == 'sleep_dispatch':
                raise OSError('disk full')
        backend.record = record
        result = run(backend, eject=False)
        self.assertFalse(result.sleep_accepted)
        self.assertNotIn('sleep', backend.calls)

    def test_failed_result_never_calls_shutdown(self):
        with patch('subprocess.run') as command:
            with self.assertRaises(RuntimeError):
                safe.request_shutdown({'ok': False})
            command.assert_not_called()

    def test_shutdown_has_no_force_flag(self):
        with patch('subprocess.run') as command:
            command.return_value.returncode = 0
            safe.request_shutdown({'ok': True})
            self.assertEqual(command.call_args.args[0], ['shutdown.exe', '/s', '/t', '0'])

    def test_journal_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(safe, 'state_path', return_value=Path(directory) / 'state.json'):
            safe.save_state({'phase': 'sleep_dispatch'})
            self.assertEqual(safe.load_state()['phase'], 'sleep_dispatch')

    def test_park_persists_outcome_and_blocks_repeat(self):
        for failure, phase in ((None, 'sleep_accepted'), ('sleep', 'isolated'), ('lock:E', 'armed')):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, \
                 patch.object(safe, 'state_path', return_value=Path(directory) / 'state.json'), \
                 patch.object(safe, 'exclusive', side_effect=lambda: nullcontext()), \
                 patch.object(safe, 'inventory', return_value={'volumes': [{'DriveLetter': None}]}) as inventory, \
                 patch.object(safe, 'WindowsBackend') as factory:
                safe.save_state({'phase': 'armed', 'target': {'index': 3, 'serial': 'ABC', 'pnp_id': 'USB-TARGET'}})
                backend = FakeBackend(failure)
                def create(snapshot, serial, record, **kwargs):
                    backend.record = record
                    return backend
                factory.side_effect = create
                result = safe.park()
                self.assertEqual(result['ok'], failure is None)
                self.assertEqual(safe.load_state()['phase'], phase)
                self.assertNotIn('eject', backend.calls)
                if phase != 'armed':
                    self.assertFalse(safe.park()['ok'])
                    self.assertEqual(inventory.call_count, 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
