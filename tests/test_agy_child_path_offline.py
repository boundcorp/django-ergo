"""Offline checks; only benign isolated Python introspection executes."""
# Stdlib-only standalone fixture intentionally uses unittest, not pytest.
# ruff: noqa: PT027

import ast
import json
import os
import runpy
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).parents[1] / "src/django_ergo/plugins/agy_child_path.py"
helper = runpy.run_path(str(MODULE))


class ChildPathTests(unittest.TestCase):
    def run_script(self, path, lookup=None):
        calls = []

        def which(name, *, path):
            calls.append((name, path))
            return lookup(name) if lookup else "/usr/bin/" + name

        with (
            patch.dict(os.environ, {"PATH": path, "AUDIT_MARKER": "keep"}, clear=True),
            patch("shutil.which", side_effect=which),
            patch("os.execve") as execute,
            patch("sys.argv", ["-c", "--model", "gemini-4-neon-high"]),
        ):
            exec(helper["AGY_CHILD_PATH_SCRIPT"], {})
            self.assertEqual(os.environ["PATH"], path)
            return calls, execute.call_args

    def test_absolute_order_spaces_duplicates_and_flags_preserved(self):
        calls, result = self.run_script(
            "./bin::/opt/tool space:/usr/bin:../bad:/bin:/usr/bin"
        )
        expected = "/opt/tool space:/usr/bin:/bin:/usr/bin"
        self.assertTrue(all(path == expected for _, path in calls))
        executable, argv, env = result.args
        self.assertEqual(executable, "/usr/bin/agy")
        self.assertEqual(argv, [executable, "--model", "gemini-4-neon-high"])
        self.assertEqual(env, {"PATH": expected, "AUDIT_MARKER": "keep"})

    def test_empty_or_relative_only_fails_before_exec(self):
        for path in ("", ".::./bin:../bin"):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(SystemExit, "no absolute"),
            ):
                self.run_script(path)

    def test_each_required_missing_or_relative_fails_closed(self):
        for name in ("agy", "bash", "git", "python3"):
            for bad in (None, "./bin/tool"):
                with (
                    self.subTest(name=name, bad=bad),
                    self.assertRaisesRegex(SystemExit, name),
                ):
                    self.run_script(
                        "/usr/bin:/bin",
                        lambda n, bad=bad, name=name: bad
                        if n == name
                        else "/usr/bin/" + n,
                    )

    def test_command_is_quoted_absolute_bootstrap_without_permission_changes(self):
        flags = ["--model", "gemini-4-neon-high", "--effort", "high"]
        argv = shlex.split(helper["agy_child_command"](flags))
        self.assertEqual(argv[:4], ["/usr/bin/python3", "-I", "-S", "-c"])
        self.assertEqual(argv[4], helper["AGY_CHILD_PATH_SCRIPT"])
        self.assertEqual(argv[5:], flags)

    def test_isolated_bootstrap_flags_and_import_origin(self):
        # Benign introspection only: no AGY, startup hooks or shadow modules.
        argv = helper["agy_child_argv"]([])
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, PYTHONPATH=directory, PYTHONINSPECT="1")
            result = subprocess.run(
                argv[:4]
                + [
                    "import sys,json,shutil; print(json.dumps([sys.flags.isolated, sys.flags.ignore_environment, sys.flags.no_site, sys.path, shutil.__file__]))"
                ],
                cwd=directory,
                env=env,
                text=True,
                capture_output=True,
                check=True,
                timeout=5,
            )
            isolated, ignored, no_site, paths, origin = json.loads(result.stdout)
            self.assertEqual((isolated, ignored, no_site), (1, 1, 1))
            self.assertNotIn(directory, paths)
            self.assertNotIn("", paths)
            self.assertFalse(origin.startswith(directory))

    def test_real_receipt_functions_equal_execution_constructor(self):
        source = MODULE.parents[1] / "bots/routing.py"
        tree = ast.parse(source.read_text())
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in ("agy_launch_plan", "agy_launch_receipt")
        ]
        # Replace only local import resolution; execute actual receipt bodies.
        for fn in functions:
            fn.body = [node for node in fn.body if not isinstance(node, ast.ImportFrom)]
        namespace = {
            "agy_child_argv": helper["agy_child_argv"],
            "agy_launch_flags": lambda model, effort: [
                "--model",
                model,
                "--effort",
                effort,
            ],
            "agy_model_slug": lambda model: model,
            "AGY_DEFAULT": "default",
        }
        exec(
            compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"),
            namespace,
        )
        flags = ["--model", "quoted model", "--effort", "high"]
        submitted = shlex.split(helper["agy_child_command"](flags))
        self.assertEqual(
            namespace["agy_launch_plan"]("quoted model", "high")["planned"]["argv"],
            submitted,
        )
        receipt = namespace["agy_launch_receipt"]("quoted model", "high")
        self.assertEqual(receipt["launched"]["argv"], submitted)
        self.assertEqual(receipt["actual_model"], "unobserved")


if __name__ == "__main__":
    unittest.main()
