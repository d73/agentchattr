import io
import unittest
from contextlib import redirect_stderr

import wrapper


class WrapperColorArgsTests(unittest.TestCase):
    def test_normalizes_names_hex_and_rgb(self):
        for value, expected in (
            ("BlUe", "#0000ff"),
            ("hex:0022AF", "#0022af"),
            ("rgb:000-34-175", "#0022af"),
            ("rgb:255-0-255", "#ff00ff"),
        ):
            with self.subTest(value=value):
                args, extra = wrapper._parse_wrapper_args(["codex"], [
                    "codex", "--color", value, "--role", "Worker", "--model", "example",
                    "--", "--color", "child-color",
                ])
                self.assertEqual(args.color, expected)
                self.assertEqual(args.role, "Worker")
                self.assertEqual(extra, ["--model", "example", "--color", "child-color"])

    def test_color_is_optional(self):
        args, extra = wrapper._parse_wrapper_args(["codex"], ["codex"])
        self.assertIsNone(args.color)
        self.assertEqual(extra, [])

    def test_rejects_invalid_colors(self):
        for value in (
            "unknown", "#0022af", "hex:0022a", "hex:0022ag", "hex:００22af",
            "rgb:256-0-0", "rgb:0-0", "rgb:0-0-0-0", "rgb:0,34,175",
            "rgb:٠-34-175", "rgb:+0-34-175", "rgb:0--1-0",
        ):
            with self.subTest(value=value), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    wrapper._parse_wrapper_args(["codex"], ["codex", "--color", value])
                self.assertEqual(error.exception.code, 2)
