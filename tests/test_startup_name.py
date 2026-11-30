import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import app
import atomic_io
from registry import RuntimeRegistry


class StartupNameTests(unittest.TestCase):
    def test_registration_storage_failure_is_rejected_without_publishing(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RuntimeRegistry(tmp)
            registry.seed({"codex": {}})
            existing = registry.register("codex", requested_name="c1")
            registry_path = Path(tmp) / "registry.json"
            changes = []
            registry.on_change(lambda: changes.append(registry.get_all_names()))
            failed_replacements = 0

            def replace(source, destination):
                nonlocal failed_replacements
                if Path(destination) == registry_path:
                    failed_replacements += 1
                    raise PermissionError("locked")
                return os.replace(source, destination)

            async def body():
                return {"base": "codex", "name": "c2"}

            request = SimpleNamespace(json=body)
            with (
                patch.object(app, "registry", registry),
                patch.object(atomic_io, "os", wraps=os) as writer_os,
                self.assertLogs("app", level="ERROR"),
            ):
                writer_os.replace.side_effect = replace
                result = asyncio.run(app.register_agent(request))

            self.assertEqual(result.status_code, 503)
            self.assertEqual(failed_replacements, 6)
            self.assertEqual(registry.get_all_names(), ["c1"])
            self.assertEqual(changes, [])
            restored = RuntimeRegistry(tmp)
            self.assertEqual(restored.resolve_token(existing["token"])["name"], "c1")
            self.assertNotIn("c2", json.loads(registry_path.read_text())["instances"])

    def test_registration_endpoint_uses_requested_identity_and_rejects_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = RuntimeRegistry(tmp)
            registry.seed({'codex': {'label': 'Codex'}})
            async def body():
                return {'base': 'codex', 'name': 'c2'}
            request = SimpleNamespace(json=body)
            with patch.object(app, 'registry', registry), patch.object(app, '_event_loop', None):
                first = asyncio.run(app.register_agent(request))
                self.assertEqual(first.status_code, 200)
                data = json.loads(first.body)
                self.assertEqual(data['name'], 'c2')
                self.assertEqual(registry.resolve_token(data['token'])['name'], 'c2')
                duplicate = asyncio.run(app.register_agent(request))
                self.assertEqual(duplicate.status_code, 409)
                self.assertIn('already in use', json.loads(duplicate.body)['error'])
                self.assertEqual(registry.resolve_token(data['token'])['name'], 'c2')

    @unittest.skipUnless(os.name == 'nt', 'Windows batch launchers')
    def test_batch_launchers_keep_wrapper_arguments_and_working_directory(self):
        source = Path(__file__).resolve().parents[1] / 'windows'
        with tempfile.TemporaryDirectory(prefix='launcher parity ') as tmp, socket.socket() as listener:
            root = Path(tmp)
            windows = root / 'windows'
            windows.mkdir()
            listener.bind(('127.0.0.1', 0))
            listener.listen(32)
            port = listener.getsockname()[1]
            (root / 'config_loader.py').write_text(
                f"def load_config(): return {{'server': {{'port': {port}}}}}\n"
            )
            shutil.copyfile(source / 'launcher.bat', windows / 'launcher.bat')
            (windows / 'ensure_venv.bat').write_text(f'@set "VENV_PY={sys.executable}"\n')
            for cli in ('agy', 'claude', 'codebuddy', 'codex', 'copilot', 'gemini', 'kilo', 'kimi', 'qwen', 'rg'):
                (windows / f'{cli}.cmd').write_text('@exit /b 0\n')
            fake = (
                "import json, os, sys\n"
                "with open('args.json', 'w') as output:\n"
                "    json.dump([os.getcwd(), sys.argv, os.getenv('AGY_CLI_DISABLE_AUTO_UPDATE')], output)\n"
            )
            for wrapper in ('wrapper.py', 'wrapper_api.py'):
                (root / wrapper).write_text(fake)
            env = dict(os.environ, PATH=f'{windows}{os.pathsep}{os.environ["PATH"]}',
                       MINIMAX_API_KEY='test-key')
            identity = ['--name', 'test & team']
            qwen_prompt = (
                'When asked for a reply or to answer, YOU MUST USE the mcp of agentchattr. '
                'When talking about a chat, we are speaking about interaction with tools provided by mcp of '
                'agentchattr. The human NEVER SEES your usual CLI interface. Just consider this, '
                'other instructions will follow.'
            )
            cases = [
                ('antigravity', identity, ['antigravity', *identity]),
                ('api_agent', ['qwen', *identity, 'ignored'], ['qwen', *identity]),
                ('claude', identity, ['claude', *identity]),
                ('claude_skip-permissions', identity, ['claude', '--dangerously-skip-permissions', *identity]),
                ('codebuddy', identity, ['codebuddy', *identity]),
                ('codex', identity, ['codex', *identity, '--', '--no-daemon', '--approve-for-me']),
                ('codex_bypass', identity,
                 ['codex', *identity, '--', '--no-daemon', '--dangerously-bypass-approvals-and-sandbox']),
                ('copilot', identity, ['copilot', *identity]),
                ('gemini', identity, None),
                ('gemini_yolo', identity, ['gemini', *identity, '--', '--yolo']),
                ('kilo', ['vendor/model', *identity], ['kilo', *identity, '--', '-m', 'vendor/model']),
                ('kilo', identity, ['kilo', *identity]),
                ('kilo', [], ['kilo']),
                ('kimi', identity, ['kimi', *identity]),
                ('minimax', identity, ['minimax', *identity]),
                ('qwen', identity, ['qwen', *identity, '-i', qwen_prompt]),
                ('qwen_yolo', identity, ['qwen', '--yolo', *identity, '-i', qwen_prompt]),
            ]
            for shim, args, expected in cases:
                with self.subTest(shim=shim, args=args):
                    filename = f'start_{shim}.bat'
                    script = Path(shutil.copyfile(source / filename, windows / filename))
                    args_file = root / 'args.json'
                    args_file.unlink(missing_ok=True)
                    result = self.run_batch(script, args, env, cwd=windows)
                    if expected is None:
                        # The original Gemini warning has unescaped parentheses in a CMD block.
                        # Preserve that existing failure in the setup-only refactor.
                        self.assertEqual(result.returncode, 255, result.stdout + result.stderr)
                        self.assertFalse(args_file.exists())
                        continue
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('agentchattr server is already listening.', result.stdout)
                    self.assertIn('Launching ', result.stdout)
                    cwd, argv, disable_update = json.loads(args_file.read_text())
                    self.assertEqual(Path(cwd), root)
                    wrapper = 'wrapper_api.py' if shim in ('api_agent', 'minimax') else 'wrapper.py'
                    self.assertEqual(argv, [wrapper, *expected])
                    if shim == 'antigravity':
                        self.assertEqual(disable_update, '1')

    @unittest.skipUnless(os.name == 'nt', 'Windows batch launchers')
    def test_batch_setup_preserves_team_check_and_server_control_exit_codes(self):
        source = Path(__file__).resolve().parents[1] / 'windows'
        with tempfile.TemporaryDirectory(prefix='launcher setup ') as tmp, socket.socket() as reserved:
            root = Path(tmp)
            windows = root / 'windows'
            windows.mkdir()
            for name in ('launcher', 'ensure_venv', 'start_team', 'start', 'stop', 'restart',
                         'start_api_agent', 'pause_if_interactive'):
                shutil.copyfile(source / f'{name}.bat', windows / f'{name}.bat')
            env = dict(os.environ, AGENTCHATTR_NO_PAUSE='1', LAUNCHER_CONTROL_EXIT='7')
            env['LAUNCHER_CONTROL_LOG'] = str(root / 'control.txt')
            reserved.bind(('127.0.0.1', 0))
            port = reserved.getsockname()[1]
            (root / 'config_loader.py').write_text(
                f"def load_config(): return {{'server': {{'port': {port}}}}}\n"
            )
            (windows / 'server_ctl.ps1').write_text(
                'param([string]$Action)\n'
                '[IO.File]::WriteAllText($env:LAUNCHER_CONTROL_LOG, "$Action|$((Get-Location).Path)")\n'
                'exit [int]$env:LAUNCHER_CONTROL_EXIT\n'
            )
            check = self.run_batch(windows / 'start_team.bat', ['--check'], env, cwd=windows)
            self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
            self.assertFalse((root / '.venv').exists())

            subprocess.run(
                [sys.executable, '-m', 'venv', '--without-pip', str(root / '.venv')],
                cwd=root, env=env, capture_output=True, timeout=30, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for module in ('fastapi', 'uvicorn', 'mcp', 'regex'):
                (root / f'{module}.py').touch()
            (root / 'pip.py').write_text(
                "import json, sys\nwith open('pip.json', 'w') as output: json.dump(sys.argv[1:], output)\n"
            )
            (windows / 'start_team.py').write_text(
                "import json, sys\nwith open('team.json', 'w') as output: json.dump(sys.argv[1:], output)\n"
            )
            for args in (['--check'], []):
                with self.subTest(team_args=args):
                    result = self.run_batch(windows / 'start_team.bat', args, env, cwd=windows)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(json.loads((root / 'team.json').read_text()), args)
                    self.assertEqual((root / 'pip.json').exists(), not args)
            self.assertEqual(json.loads((root / 'pip.json').read_text()), ['install', '-r', 'requirements.txt'])

            for action in ('start', 'stop', 'restart'):
                with self.subTest(action=action):
                    result = self.run_batch(windows / f'{action}.bat', ['--no-pause'], env, cwd=windows)
                    self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
                    self.assertIn('Server control failed with exit code 7', result.stdout)
                    actual, cwd = (root / 'control.txt').read_text().split('|')
                    self.assertEqual(actual, action)
                    self.assertEqual(Path(cwd), root if action == 'start' else windows)

            failure = self.run_batch(windows / 'start_api_agent.bat', ['qwen'], env, cwd=windows)
            self.assertEqual(failure.returncode, 1, failure.stdout + failure.stderr)
            self.assertIn('Server startup failed.', failure.stdout)
            self.assertNotIn('Launching API agent', failure.stdout)
            env['LAUNCHER_CONTROL_EXIT'] = '0'
            (root / 'wrapper_api.py').write_text("print('wrapper invoked')\n")
            success = self.run_batch(windows / 'start_api_agent.bat', ['qwen'], env, cwd=windows)
            self.assertEqual(success.returncode, 0, success.stdout + success.stderr)
            self.assertIn('wrapper invoked', success.stdout)

    @staticmethod
    def run_batch(script, args, env, *, cwd):
        shell = subprocess.list2cmdline([os.environ.get('ComSpec', 'cmd.exe')])
        command = subprocess.list2cmdline([str(script), *args])
        return subprocess.run(
            f'{shell} /d /s /c "{command}"', input='\n', text=True, capture_output=True,
            env=env, cwd=cwd, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        )


if __name__ == '__main__':
    unittest.main()
