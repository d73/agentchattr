"""Check classifier behavior with isolated fixtures and shipped patterns."""
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import unittest

from pattern_loader import ROOT, PatternStore, compile_rule, parse_file, preview, validate_files


class PatternLoaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ('_shared', 'codex', 'claude'):
            folder = self.root / name
            folder.mkdir()
            for state in ('working', 'idle', 'needs_input'):
                (folder / f'{state}.txt').write_text('# patterns\n', encoding='utf-8')
        self.write('_shared', 'working', 'WORKING\n')
        self.write('_shared', 'idle', 'DONE\n')
        self.write('codex', 'needs_input', 'APPROVE\n')
        self.now = 100.0
        self.store = PatternStore('codex', self.root, clock=lambda: self.now)

    def write(self, agent, state, text):
        (self.root / agent / f'{state}.txt').write_text(text, encoding='utf-8')

    def advance(self):
        self.now += 6

    def test_precedence_case_and_agent_isolation(self):
        self.assertEqual(self.store.classify('DONE\nWORKING\napprove')[0], 'needs_input')
        self.assertEqual(self.store.classify('DONE\nWORKING')[0], 'working')
        self.assertEqual(self.store.classify('DONE')[0], 'idle')
        self.assertEqual(PatternStore('claude', self.root).classify('APPROVE')[0], None)
        self.assertEqual(PatternStore('../codex', self.root).classify('APPROVE')[0], None)

    def test_readable_rules_normalize_and_never_cross_rows(self):
        self.write('codex', 'needs_input', r"""# comment
Allow * for this session
starts: Press enter
ends: [y/n]
contains: narrow phrase
\# literal hash
A literal \* star
""")
        self.advance()
        for line in ('❯ Allow commands for this session (y) │', 'Press Enter to continue',
                     'confirm [Y/N]', 'one narrow phrase here', '# literal hash', 'A literal * star'):
            self.assertEqual(self.store.classify(line)[0], 'needs_input', line)
        for line in ('"Allow commands for this session"', 'Allow ' + 'x' * 61 + ' for this session',
                     'Allow commands\nfor this session', 'A literal x star'):
            self.assertIsNone(self.store.classify(line)[0], line)

    def test_rule_whitespace_and_preview_contains_warning(self):
        self.write('codex', 'needs_input', '1.  Yes,\tproceed\ncontains: narrow  phrase\n')
        self.advance()
        self.assertEqual(self.store.classify('1. Yes, proceed')[0], 'needs_input')
        self.assertEqual(self.store.classify('1.   Yes,\tproceed')[0], 'needs_input')
        for screen, warning in (('short narrow phrase', False),
                                ('A' * 81 + ' narrow phrase', True),
                                ('A' * 81 + ' unrelated', False),
                                ('1. Yes, proceed\n' + 'A' * 81 + ' narrow phrase', False)):
            output = StringIO()
            with redirect_stdout(output):
                preview(screen, self.store)
            self.assertEqual('Warning:' in output.getvalue(), warning, screen)

    def test_reload_valid_change_without_restart(self):
        self.assertIsNone(self.store.classify('NEW PROMPT')[0])
        self.write('codex', 'needs_input', 'APPROVE\nNEW PROMPT\n')
        self.advance()
        state, matched = self.store.classify('NEW PROMPT')
        self.assertEqual(state, 'needs_input')
        self.assertEqual(matched[1], 2)

    def test_invalid_or_missing_file_keeps_whole_last_known_good_set(self):
        self.write('codex', 'needs_input', 're: [broken\n')
        self.write('_shared', 'working', 'CHANGED\n')
        self.advance()
        with self.assertLogs('pattern_loader', level='WARNING') as log:
            self.assertEqual(self.store.classify('APPROVE')[0], 'needs_input')
        self.assertIn('needs_input.txt:1', log.output[0])
        self.assertEqual(self.store.classify('WORKING')[0], 'working')
        (self.root / 'codex' / 'needs_input.txt').unlink()
        self.advance()
        with self.assertLogs('pattern_loader', level='WARNING'):
            self.assertEqual(self.store.classify('APPROVE')[0], 'needs_input')

    def test_row_window_and_multi_line_question_pairing(self):
        self.assertIsNone(self.store.classify(['APPROVE'] + [''] * 21)[0])
        self.assertIsNone(self.store.classify('Would you like to make the following edits?')[0])
        self.assertEqual(self.store.classify('Would you like to make the following edits?\n1. Yes')[0], 'needs_input')

    def test_pathological_expression_has_enforced_timeout(self):
        self.write('codex', 'needs_input', 're: (a+)+$\n')
        self.advance()
        with self.assertLogs('pattern_loader', level='WARNING'):
            self.assertEqual(self.store.classify('a' * 1900 + '!')[0], 'unavailable')
            self.assertEqual(self.store.classify('a' * 1900 + '!')[0], 'unavailable')
            state, match = self.store.classify('a' * 1900 + '!')
        self.assertEqual(state, 'needs_input')
        self.assertEqual(match[0], '<repeated timeout>')
        self.assertEqual(self.store.classify('DONE')[0], 'idle')
        with self.assertLogs('pattern_loader', level='WARNING'):
            self.assertEqual(self.store.classify('a' * 1900 + '!')[0], 'unavailable')

    def test_numbered_profiles_use_the_exact_directory(self):
        self.assertIsNone(PatternStore('codex-2', self.root).classify('APPROVE')[0])
        (self.root / 'codex-2').mkdir()
        for state in ('working', 'idle', 'needs_input'):
            self.write('codex-2', state, '')
        self.write('codex-2', 'needs_input', 'CUSTOM APPROVAL\n')
        numbered = PatternStore('codex-2', self.root)
        self.assertEqual(numbered.classify('CUSTOM APPROVAL')[0], 'needs_input')
        self.assertIsNone(numbered.classify('APPROVE')[0])

    def test_syntax_check_accepts_any_valid_regex_and_reports_invalid_line(self):
        self.write('codex', 'working', '# comment\n*\nnew valid expression\n')
        self.assertEqual(validate_files(self.root), [])
        self.write('codex', 'working', '# comment\nre: [invalid\n')
        self.assertIn('working.txt:2', validate_files(self.root)[0])

    def test_unknown_named_matcher_reports_location_and_retains_the_previous_set(self):
        self.write('codex', 'needs_input', '# comment\nmatch: nonexistent matcher\n')
        self.write('_shared', 'working', 'CHANGED\n')
        expected_error = "needs_input.txt:2: unknown screen matcher 'nonexistent matcher'"
        self.assertIn(expected_error, validate_files(self.root)[0])

        self.advance()
        with self.assertLogs('pattern_loader', level='WARNING') as log:
            self.assertEqual(self.store.classify('APPROVE')[0], 'needs_input')
        self.assertIn(expected_error, log.output[0])
        self.assertEqual(self.store.classify('WORKING')[0], 'working')
        self.assertIsNone(self.store.classify('CHANGED')[0])

        self.write('codex', 'needs_input', 'MATCH: CODEX APPROVAL - ALLOW ONCE\n')
        self.advance()
        self.assertEqual(self.store.classify('1. Yes, just this once (shift+tab)')[0], 'needs_input')
        self.assertEqual(self.store.classify('CHANGED')[0], 'working')
        self.assertIsNone(self.store.classify('APPROVE')[0])

    def test_isolated_codex_fixtures_cover_new_approval_and_trailing_status(self):
        fixtures = Path(__file__).parent / 'fixtures/screen_patterns'
        store = PatternStore('codex', fixtures)
        for line in ('› 1. Yes, just this once (y)',
                     '2. Yes, and allow these permissions for this session'):
            self.assertEqual(store.classify(line)[0], 'needs_input')
        self.assertEqual(store.classify('• Working (3s • esc to interrupt) · 1 background terminal running')[0], 'working')
        self.assertIsNone(store.classify('1 background terminal running · /ps to view')[0])


    def test_codex_idle_title_matches_only_the_footer_title_segment(self):
        store = PatternStore('codex', Path(__file__).parent / 'fixtures/screen_patterns')
        # Footer shape taken from a real Codex screenshot: "<model> · <folder> · <session title>".
        footer = 'GPT-6.1 Terra medium · ~/Documents/Github · '
        self.assertEqual(store.classify(footer + 'I am idle')[0], 'idle')
        self.assertEqual(store.classify(footer + 'I am idle\n• Working (3s • esc to interrupt)')[0], 'working')
        for prose in ('Do not claim I am idle while working', 'The agent said: I am idle', '> I am idle',
                      footer + 'I am idle again soon', footer + 'Agentchattr status investigation'):
            self.assertIsNone(store.classify(prose)[0], prose)

    def test_isolated_claude_fixtures_cover_permission_plan_form_and_status_screens(self):
        # Screens are written from memory of Claude Code's interface, not captured from a live session.
        store = PatternStore('claude', Path(__file__).parent / 'fixtures/screen_patterns')
        edit_menu = ['Do you want to make this edit to app.py?', '❯ 1. Yes', '  2. Yes, allow all edits during this session (shift+tab)',
                     '  3. No, and tell Claude what to do differently (esc)']
        shell_menu = ['Do you want to proceed?', '❯ 1. Yes', "  2. Yes, and don't ask again for git commands in /repo",
                      '  3. No, and tell Claude what to do differently (esc)']
        plan = ['Would you like to proceed?', '❯ 1. Yes, and auto-accept edits', '  2. Yes, and manually approve edits', '  3. No, keep planning']
        form = ['Which approach?', '❯ 1. Option A', '  2. Option B', 'Enter to select · ↑/↓ to navigate · Esc to cancel']
        for name, screen in (('edit', edit_menu), ('shell', shell_menu), ('plan', plan), ('form', form)):
            self.assertEqual(store.classify(screen)[0], 'needs_input', name)
        self.assertEqual(store.classify('✻ Thinking… (12s · esc to interrupt)')[0], 'working')
        self.assertEqual(store.classify('✢ Pondering… (esc to interrupt)')[0], 'working')
        self.assertEqual(store.classify(['✻ Worked for 1m 3s', '> '])[0], 'idle')
        # A working line beats a done line, and a prompt beats both.
        self.assertEqual(store.classify(['✻ Worked for 1m 3s', '✢ Pondering… (esc to interrupt)'])[0], 'working')
        self.assertEqual(store.classify(['✢ Pondering… (esc to interrupt)'] + plan)[0], 'needs_input')

    def test_isolated_claude_fixtures_ignore_quoted_text(self):
        store = PatternStore('claude', Path(__file__).parent / 'fixtures/screen_patterns')
        for quoted in ('The menu says: 3. No, and tell Claude what to do differently (esc)',
                       'I will say "Would you like to proceed?" with 1. Yes, and auto-accept edits',
                       'Press esc to interrupt (esc to interrupt) when needed',
                       'Enter to select and then Esc to cancel later'):
            self.assertIsNone(store.classify(quoted)[0], quoted)

    def test_antigravity_spinner_line_means_working(self):
        # The first line is the spinner text Derek pasted from a live Agy session.
        store = PatternStore('antigravity', Path(__file__).parent / 'fixtures/screen_patterns')
        for frame in '⣾⣽⣻⢿⡿⣟⣯⣷':        # the spinner's animation frames
            self.assertEqual(store.classify(f'{frame}  Calling MCP tool...')[0], 'working', frame)
        self.assertEqual(store.classify('⣾  Thinking')[0], 'working')
        self.assertEqual(store.classify(['│ ⣾  Generating response...', '> '])[0], 'working')
        # Not a spinner: no glyph, glyph mid-line, glyph-only rows (braille art), or a non-label after the glyph.
        # Braille cells that are not spinner frames: blank cell, full cell (progress bar), other dots patterns.
        for other in ('⠀', '⣿', '⠋', '⠙'):
            self.assertIsNone(store.classify(f'{other}  Normal output')[0], other)
        self.assertIsNone(store.classify('⣿  Progress bar 40%')[0])
        for quiet in ('Calling MCP tool...', 'status ⣾  Calling MCP tool...', '⣿⣿⣿⣿', '⣾  ',
                      '⣾  ...', 'The spinner shows ⣾  Calling MCP tool...'):
            self.assertIsNone(store.classify(quiet)[0], quiet)
        # Only the live bottom rows count: a spinner line scrolled far up does not.
        self.assertIsNone(store.classify(['⣾  Calling MCP tool...'] + ['output'] * 14)[0])


class DistributedPatternTests(unittest.TestCase):
    def test_distributed_patterns_compile(self):
        self.assertEqual(validate_files(), [])

    def test_shipped_named_matchers_match_the_exact_legacy_regexes_in_order(self):
        fixtures = Path(__file__).parent / 'fixtures/screen_patterns'
        count = 0
        for file in sorted(ROOT.glob('*/*.txt')):
            relative = file.relative_to(ROOT)
            with self.subTest(file=relative):
                rules = [rule.strip() for _, rule in parse_file(file)]
                self.assertFalse(any(rule.lower().startswith('re:') for rule in rules))
                named = [rule for rule in rules if rule.lower().startswith('match:')]
                fixture = fixtures / relative
                legacy = ([rule for _, rule in parse_file(fixture) if rule.lower().startswith('re:')]
                          if fixture.is_file() else [])
                self.assertEqual(len(named), len(legacy))
                for modern, original in zip(named, legacy, strict=True):
                    compiled, raw = compile_rule(modern)
                    expected, expected_raw = compile_rule(original)
                    self.assertEqual((compiled.pattern, compiled.flags, raw),
                                     (expected.pattern, expected.flags, expected_raw))
                    count += 1
        self.assertEqual(count, 13)

    def test_named_matcher_keeps_the_original_row_and_profile_scope(self):
        spinner = '⣾  Calling MCP tool...'
        store = PatternStore('antigravity')
        self.assertEqual(store.classify('│ ' + spinner)[0], 'working')
        self.assertIsNone(store.classify('❯ ' + spinner)[0])
        self.assertIsNone(PatternStore('codex').classify(spinner)[0])

    def test_trigger_echo_does_not_request_attention(self):
        store = PatternStore('codex')
        wrapped_channel_prompt = [
            'use mcp to read',
            "#general - you're mentioned, take appropriate action and respond",
        ]
        wrapped_job_prompt = [
            'use mcp to read',
            "job_id=42 - you're mentioned in a job thread, take appropriate action and respond",
        ]
        for screen in (['use mcp to read'], wrapped_channel_prompt, wrapped_job_prompt):
            with self.subTest(screen=screen):
                self.assertIsNone(store.classify(screen)[0])

        for wrapped_prompt in (wrapped_channel_prompt, wrapped_job_prompt):
            with self.subTest(wrapped_prompt=wrapped_prompt):
                screen = [*wrapped_prompt, 'Apply these changes? [y/n]']
                self.assertEqual(store.classify(screen)[0], 'needs_input')


if __name__ == '__main__':
    unittest.main()
