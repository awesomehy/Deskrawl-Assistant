"""Fallback keeps the UI responsive without releasing its mutation slot."""
from contextlib import ExitStack
from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

from deskrawl_assistant.game_compatibility import CompatibilityError
from deskrawl_assistant.models import ValidationError
from tests import test_adaptations


class FallbackConcurrencyTests(unittest.TestCase):
    setUp = test_adaptations.ServiceTests.setUp

    def prepare(self):
        previous = test_adaptations.downloaded_fixture(self.service.adaptations, self.game_root,
                                                       identity='previous-synthetic')
        self.service.adaptations.commit(previous, remember=False)
        self.service.adaptations.commit(self.package, remember=False)
        self.service.busy = True
        self.service.operation_kind = 'connect'
        return previous

    def run_fallback(self):
        worker = threading.Thread(target=self.service._adaptation_connect_failed)
        self.service.worker = worker
        worker.start()
        return worker

    def assert_ui_available_and_writes_blocked(self):
        acquired = self.service.guard.acquire(timeout=0.3)
        self.assertTrue(acquired, 'Network and file checks must not hold the UI lock')
        try:
            self.assertTrue(self.service.busy)
            self.assertEqual(self.service.adaptation_state()['phase'], 'switching')
            with self.assertRaises(ValidationError):
                self.service.start('connect')
            with self.assertRaises(ValidationError):
                self.service.adaptation_start('check')
        finally:
            self.service.guard.release()

    def test_network_interface_and_commit_precheck_run_outside_ui_lock(self):
        previous = self.prepare()
        for stage in ('check', 'verify_game', 'prepare_commit'):
            with self.subTest(stage=stage), ExitStack() as stack:
                entered, release = threading.Event(), threading.Event()
                token = object()
                results = {'check': {}, 'verify_game': previous, 'prepare_commit': token}

                def operation(name):
                    def call(*_):
                        if name == stage:
                            entered.set()
                            if not release.wait(3):
                                raise RuntimeError('Test did not release the simulated check')
                        return results[name]
                    return call

                stack.enter_context(patch.object(self.service.adaptations, 'mark_failed'))
                stack.enter_context(patch.object(self.service.adaptations, 'is_failed', return_value=False))
                for name in results:
                    stack.enter_context(patch.object(self.service.adaptations, name, side_effect=operation(name)))
                applied = stack.enter_context(patch.object(self.service, '_apply_adaptation'))
                worker = self.run_fallback()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assert_ui_available_and_writes_blocked()
                finally:
                    release.set()
                    worker.join(3)
                self.assertFalse(worker.is_alive())
                applied.assert_called_once_with(previous, remember=False, prepared=token)
                # Only the connect worker's own finalizer may release this slot.
                self.assertTrue(self.service.busy)
                self.assertEqual(self.service.operation_kind, 'connect')
                self.assertEqual(self.service.adaptation_phase, 'idle')

    def test_shutdown_during_verification_never_applies_or_closes_connection(self):
        previous = self.prepare()
        entered, release = threading.Event(), threading.Event()

        def verify(_):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('Test did not release verification')
            return previous

        with patch.object(self.service.adaptations, 'check'), \
             patch.object(self.service.adaptations, 'verify_game', side_effect=verify), \
             patch.object(self.service.adaptations, 'prepare_commit', return_value=object()), \
             patch.object(self.service, '_apply_adaptation') as apply, \
             patch.object(self.client, 'close') as close:
            worker = self.run_fallback()
            try:
                self.assertTrue(entered.wait(2))
                self.assert_ui_available_and_writes_blocked()
                with self.service.guard:
                    self.service.closed.set()
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            apply.assert_not_called()
            close.assert_not_called()
        self.assertIs(self.service.adaptations.active, self.package)

    def test_connect_worker_does_not_wrap_recovery_in_ui_lock(self):
        previous = self.prepare()
        self.service.busy = False
        entered, release = threading.Event(), threading.Event()

        def check():
            entered.set()
            if not release.wait(3):
                raise RuntimeError('Test did not release the catalogue response')

        with patch.object(self.client, 'connect', side_effect=CompatibilityError('Synthetic interface changed')), \
             patch.object(self.service.adaptations, 'check', side_effect=check), \
             patch.object(self.service.adaptations, 'verify_game', return_value=previous), \
             patch.object(self.service.adaptations, 'prepare_commit', return_value=None), \
             patch.object(self.service, '_apply_adaptation') as apply:
            self.service.start('connect')
            worker = self.service.worker
            try:
                self.assertTrue(entered.wait(2))
                self.assert_ui_available_and_writes_blocked()
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            apply.assert_called_once_with(previous, remember=False, prepared=None)
        self.assertFalse(self.service.busy)
        task = self.service.adaptation_task
        if task is not None:
            task.join(3)

    def test_changed_active_or_previous_package_is_not_overwritten(self):
        previous = self.prepare()
        for changed in ('active', 'previous'):
            with self.subTest(changed=changed):
                self.service.adaptations.active = self.package
                self.service.adaptations.previous = previous
                self.service.adaptation_error = 'Keep newer state'
                replacement = replace(self.package, manifest=dict(self.package.manifest, id='newer-synthetic'))

                def prepare(_):
                    with self.service.guard:
                        setattr(self.service.adaptations, changed, replacement)
                    return object()

                with patch.object(self.service.adaptations, 'check'), \
                     patch.object(self.service.adaptations, 'is_failed', return_value=False), \
                     patch.object(self.service.adaptations, 'verify_game', return_value=previous), \
                     patch.object(self.service.adaptations, 'prepare_commit', side_effect=prepare), \
                     patch.object(self.service, '_apply_adaptation') as apply:
                    self.service._adaptation_connect_failed()
                    apply.assert_not_called()
                self.assertIs(getattr(self.service.adaptations, changed), replacement)
                self.assertEqual(self.service.adaptation_error, 'Keep newer state')

    def test_waiting_for_periodic_check_does_not_own_ui_lock(self):
        previous = self.prepare()
        entered, release, recovering = threading.Event(), threading.Event(), threading.Event()

        def checking():
            entered.set()
            release.wait(3)
            with self.service.guard:
                self.service.adaptation_phase = 'idle'

        self.service.adaptation_phase = 'checking'
        task = threading.Thread(target=checking)
        self.service.adaptation_task = task
        task.start()
        with patch.object(self.service.adaptations, 'mark_failed', side_effect=lambda *_: recovering.set()), \
             patch.object(self.service.adaptations, 'check'), \
             patch.object(self.service.adaptations, 'verify_game', return_value=previous), \
             patch.object(self.service.adaptations, 'prepare_commit', return_value=None), \
             patch.object(self.service, '_apply_adaptation') as apply:
            worker = self.run_fallback()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(recovering.wait(2))
                acquired = self.service.guard.acquire(timeout=0.3)
                self.assertTrue(acquired)
                if acquired:
                    self.service.guard.release()
            finally:
                release.set()
                task.join(3)
                worker.join(3)
            self.assertFalse(worker.is_alive())
            apply.assert_called_once_with(previous, remember=False, prepared=None)

    def test_direct_fallback_restores_its_own_busy_slot_on_failure(self):
        self.prepare()
        self.service.busy = False
        with patch.object(self.service.adaptations, 'check', side_effect=OSError('temporary network failure')), \
             patch.object(self.service, '_apply_adaptation') as apply:
            self.service._adaptation_connect_failed()
            apply.assert_not_called()
        self.assertFalse(self.service.busy)
        self.assertEqual(self.service.adaptation_phase, 'idle')
        self.assertIs(self.service.adaptations.active, self.package)


if __name__ == '__main__':
    unittest.main()
