import io
import json
import unittest
import urllib.error
from unittest.mock import patch

import wrapper


class RegistrationRetryTests(unittest.TestCase):
    def test_registration_converts_a_display_name_and_preserves_label_preferences(self):
        for name, label, expected_id, expected_label in (
            ("Build God 2", None, "build-god-2", "Build God 2"),
            ("  Big Bird 1!  ", "Helper", "big-bird-1", "Helper"),
            ("c2", None, "c2", None),
        ):
            with self.subTest(name=name, label=label), patch('urllib.request.urlopen') as urlopen:
                response = urlopen.return_value.__enter__.return_value
                response.read.return_value = json.dumps({"name": expected_id}).encode()
                self.assertEqual(wrapper._register_instance(8300, "codex", label, name)["name"], expected_id)
                urlopen.assert_called_once()
                registration = json.loads(urlopen.call_args.args[0].data)
                self.assertEqual((registration["base"], registration["name"], registration["label"]),
                                 ("codex", expected_id, expected_label))

    def test_empty_conversion_remains_an_explicit_invalid_name(self):
        detail = "Name must be 1–40 lowercase letters, digits or internal hyphens"
        error = urllib.error.HTTPError(
            'http://localhost', 409, 'Conflict', {}, io.BytesIO(json.dumps({'error': detail}).encode()),
        )
        with patch('urllib.request.urlopen', side_effect=error) as urlopen:
            with self.assertRaisesRegex(RuntimeError, detail):
                wrapper._register_instance(8300, 'codex', name='!!!')
            urlopen.assert_called_once()
            self.assertEqual(json.loads(urlopen.call_args.args[0].data)['name'], '')

    def test_release_after_window_shutdown_and_lease_expiry(self):
        clock = [0]
        def register(*args, **kwargs):
            if clock[0] < 30:
                raise wrapper.NameInUseError('in use')
            return {'name': 'c2'}
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(wrapper, '_register_instance', side_effect=register), \
             patch.object(wrapper.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(wrapper.time, 'sleep', side_effect=sleep):
            self.assertEqual(wrapper._register_at_startup(8300, 'codex', 'c2', 'c2'), {'name': 'c2'})
        self.assertEqual(clock[0], 30)

    def test_conflict_then_release(self):
        conflict = wrapper.NameInUseError('Name already in use: c2')
        with patch.object(wrapper, '_register_instance', side_effect=[conflict, {'name': 'c2'}]) as register, \
             patch.object(wrapper.time, 'sleep') as sleep:
            self.assertEqual(wrapper._register_at_startup(8300, 'codex', 'c2', 'c2'), {'name': 'c2'})
        self.assertEqual(register.call_count, 2)
        sleep.assert_called_once()

    def test_conflict_announces_retry_once(self):
        conflict = wrapper.NameInUseError('in use')
        with patch.object(wrapper, '_register_instance', side_effect=[conflict, conflict, {'name': 'c2'}]), \
             patch.object(wrapper.time, 'sleep'), patch('builtins.print') as output:
            wrapper._register_at_startup(8300, 'codex', 'c2', 'c2')
        output.assert_called_once_with('  Name c2 is in use. Retrying for up to 40 seconds...', flush=True)

    def test_live_owner_is_not_replaced_after_deadline(self):
        with patch.object(wrapper, '_register_instance', side_effect=wrapper.NameInUseError('in use')) as register, \
             patch.object(wrapper.time, 'monotonic', side_effect=[0, 1, 2]), \
             patch.object(wrapper.time, 'sleep'):
            with self.assertRaises(wrapper.NameInUseError):
                wrapper._register_at_startup(8300, 'codex', 'c2', 'c2', timeout=2)
        self.assertEqual(register.call_count, 2)

    def test_other_registration_errors_are_not_retried(self):
        with patch.object(wrapper, '_register_instance', side_effect=RuntimeError('invalid name')) as register:
            with self.assertRaisesRegex(RuntimeError, 'invalid name'):
                wrapper._register_at_startup(8300, 'codex', 'bad', 'bad')
        register.assert_called_once()

    def test_http_conflict_is_classified_for_requested_name_only(self):
        def error(message):
            body = io.BytesIO(json.dumps({'error': message}).encode())
            return urllib.error.HTTPError('http://localhost', 409, 'Conflict', {}, body)
        with patch('urllib.request.urlopen', side_effect=error('Name already in use: c2')):
            with self.assertRaises(wrapper.NameInUseError):
                wrapper._register_instance(8300, 'codex', name='C2')
        with patch('urllib.request.urlopen', side_effect=error('That name is reserved')):
            with self.assertRaises(RuntimeError) as raised:
                wrapper._register_instance(8300, 'codex', 'c2', 'c2')
            self.assertNotIsInstance(raised.exception, wrapper.NameInUseError)

    def test_startup_sends_role_but_ordinary_registration_does_not(self):
        with patch('urllib.request.urlopen') as urlopen:
            response = urlopen.return_value.__enter__.return_value
            response.read.return_value = b'{"name": "codex", "role": "Worker"}'
            wrapper._register_at_startup(8300, "codex", None, None, role="Worker")
            self.assertEqual(json.loads(urlopen.call_args.args[0].data)["role"], "Worker")

            response.read.return_value = b'{"name": "codex"}'
            wrapper._register_instance(8300, "codex")
            self.assertNotIn("role", json.loads(urlopen.call_args.args[0].data))

    def test_older_server_releases_identity_and_reports_update_required(self):
        with patch('urllib.request.urlopen') as urlopen:
            response = urlopen.return_value.__enter__.return_value
            response.read.return_value = b'{"name": "codex", "token": "fixture-token"}'
            with self.assertRaisesRegex(RuntimeError, "startup role; update and restart"):
                wrapper._register_instance(8300, "codex", role="Worker")

            self.assertEqual(urlopen.call_count, 2)
            release_request = urlopen.call_args.args[0]
            self.assertTrue(release_request.full_url.endswith("/api/deregister/codex"))
            self.assertEqual(release_request.get_header("Authorization"), "Bearer fixture-token")

    def test_color_is_sent_on_startup_and_fresh_registration_only_when_supplied(self):
        with patch("urllib.request.urlopen") as urlopen:
            response = urlopen.return_value.__enter__.return_value
            response.read.return_value = b'{"name":"codex","color":"#0022af","role":"Worker"}'
            wrapper._register_at_startup(8300, "codex", None, None, role="Worker", color="#0022af")
            self.assertEqual(json.loads(urlopen.call_args.args[0].data)["role"], "Worker")
            self.assertEqual(json.loads(urlopen.call_args.args[0].data)["color"], "#0022af")

            wrapper._register_instance(8300, "codex", color="#0022af")
            self.assertEqual(json.loads(urlopen.call_args.args[0].data)["color"], "#0022af")
            self.assertNotIn("role", json.loads(urlopen.call_args.args[0].data))

            wrapper._register_instance(8300, "codex")
            self.assertNotIn("color", json.loads(urlopen.call_args.args[0].data))


if __name__ == '__main__':
    unittest.main()
