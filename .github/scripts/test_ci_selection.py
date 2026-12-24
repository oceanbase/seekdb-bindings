#!/usr/bin/env python3
"""Verify CI job selection rules for PR and main-branch workflows."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ci


def expected(**overrides):
    selection = {
        "format_check": False,
        "engine": False,
        "test": False,
        "node_test": False,
        "macos_runtime_test": False,
        "asan_ubsan_test": False,
    }
    selection.update(overrides)
    return selection


class JobSelectionTest(unittest.TestCase):
    def test_documentation_only_skips_all_build_jobs(self):
        paths = [
            "README.md",
            "README_CN.md",
            "CONTRIBUTING.md",
            "docs/architecture.md",
            ".github/ISSUE_TEMPLATE/bug.md",
            ".github/pull_request_template.md",
            "licenses/README.md",
        ]
        self.assertEqual(ci.select_jobs(paths), expected())

    def test_rust_only_skips_unrelated_native_jobs(self):
        # Mirrors PR #82 / PR #101: Rust binding + workflow + root metadata.
        paths = [
            "rust/src/lib.rs",
            "rust/Cargo.toml",
            "rust/bundles/manifest-1.4.1.json",
            ".github/workflows/rust-binding.yml",
            ".github/workflows/publish-rust.yml",
            "README.md",
            ".gitignore",
        ]
        self.assertEqual(ci.select_jobs(paths), expected())
        self.assertEqual(ci.select_jobs(paths, event_name="push"), expected())

    def test_python_only_runs_build_and_test_only(self):
        self.assertEqual(
            ci.select_jobs(["python/pylibseekdb/__init__.py", "python/tests/seekdb_test.py"]),
            expected(engine=True, test=True),
        )
        self.assertEqual(
            ci.select_jobs(["python/src/bindings.cpp"]),
            expected(format_check=True, engine=True, test=True),
        )
        self.assertEqual(
            ci.select_jobs(["python/CMakeLists.txt"]),
            expected(engine=True, test=True, asan_ubsan_test=True),
        )
        self.assertEqual(
            ci.select_jobs(["python/pyproject.toml"]),
            expected(engine=True, test=True, node_test=True),
        )

    def test_typescript_only_runs_node_job_and_relevant_checks(self):
        self.assertEqual(
            ci.select_jobs(["typescript/src/index.ts", "typescript/test/binding.test.mjs"]),
            expected(engine=True, node_test=True),
        )
        self.assertEqual(
            ci.select_jobs(["typescript/native/seekdb_node.c"]),
            expected(format_check=True, engine=True, node_test=True),
        )
        self.assertEqual(
            ci.select_jobs(["typescript/scripts/macos-runtime.mjs"]),
            expected(engine=True, node_test=True, macos_runtime_test=True),
        )

    def test_shared_native_and_packaging_dependencies(self):
        self.assertEqual(
            ci.select_jobs(["lib/src/seekdb.c"]),
            expected(
                format_check=True,
                engine=True,
                test=True,
                node_test=True,
                asan_ubsan_test=True,
            ),
        )
        self.assertEqual(
            ci.select_jobs(["lib/include/seekdb/seekdb.h"]),
            expected(
                format_check=True,
                engine=True,
                test=True,
                node_test=True,
                asan_ubsan_test=True,
            ),
        )
        for path in ("CMakeLists.txt", "CMakePresets.json", ".gitmodules", "deps/mariadb-connector-c"):
            with self.subTest(path=path):
                self.assertEqual(
                    ci.select_jobs([path]),
                    expected(engine=True, test=True, node_test=True, asan_ubsan_test=True),
                )
        self.assertEqual(
            ci.select_jobs(["deps/googletest"]),
            expected(engine=True, test=True, asan_ubsan_test=True),
        )
        for path in (
            "deps/openssl",
            "scripts/docker/bindings-manylinux.Dockerfile",
            "scripts/stage-license-bundle.py",
            "licenses/openssl/LICENSE.txt",
            "LICENSE",
            "NOTICE",
        ):
            with self.subTest(path=path):
                self.assertEqual(ci.select_jobs([path]), expected(engine=True, node_test=True))

    def test_workflow_scripts_and_formatting_config(self):
        self.assertEqual(
            ci.select_jobs([".github/workflows/pr-ci.yml"]),
            expected(
                format_check=True,
                engine=True,
                test=True,
                node_test=True,
                macos_runtime_test=True,
                asan_ubsan_test=True,
            ),
        )
        self.assertEqual(
            ci.select_jobs([".github/workflows/pr-ci.yml"], event_name="push"),
            expected(
                engine=True,
                test=True,
                node_test=True,
                macos_runtime_test=True,
                asan_ubsan_test=True,
            ),
        )
        self.assertEqual(
            ci.select_jobs([".github/scripts/ci.py"]),
            expected(
                format_check=True,
                engine=True,
                test=True,
                node_test=True,
                asan_ubsan_test=True,
            ),
        )
        self.assertEqual(
            ci.select_jobs([".github/scripts/test_macos_runtime.py"]),
            expected(macos_runtime_test=True),
        )
        for path in (".clang-format", ".clang-format-version"):
            with self.subTest(path=path):
                self.assertEqual(ci.select_jobs([path]), expected(format_check=True))
                self.assertEqual(ci.select_jobs([path], event_name="push"), expected())
        self.assertEqual(ci.select_jobs([".github/scripts/test_ci_selection.py"]), expected())

    def test_mixed_changes_run_union_of_affected_jobs(self):
        self.assertEqual(
            ci.select_jobs(["rust/src/lib.rs", "python/tests/seekdb_test.py"]),
            expected(engine=True, test=True),
        )
        self.assertEqual(
            ci.select_jobs(["rust/src/lib.rs", "typescript/src/index.ts"]),
            expected(engine=True, node_test=True),
        )
        self.assertEqual(
            ci.select_jobs(["python/pylibseekdb/__init__.py", "typescript/native/seekdb_node.c"]),
            expected(format_check=True, engine=True, test=True, node_test=True),
        )

    def test_unknown_path_and_fallback_fail_safe(self):
        self.assertEqual(
            ci.select_jobs(["new_shared_config.toml"]),
            expected(
                format_check=True,
                engine=True,
                test=True,
                node_test=True,
                macos_runtime_test=True,
                asan_ubsan_test=True,
            ),
        )
        self.assertEqual(
            ci.select_jobs([], event_name="push", fallback_all=True),
            expected(
                engine=True,
                test=True,
                node_test=True,
                macos_runtime_test=True,
                asan_ubsan_test=True,
            ),
        )

    def test_unrelated_platform_and_release_files_skip_pr_ci(self):
        paths = [
            "android/build.sh",
            "java/src/main/java/com/oceanbase/seekdb/SeekDB.java",
            "cmake/android-arm64-toolchain.cmake",
            "cmake/mingw-w64-x86_64-toolchain.cmake",
            ".github/workflows/android-smoke.yml",
            ".github/workflows/package.yml",
            ".github/workflows/release.yml",
            ".github/scripts/release.py",
            ".github/scripts/smoke_packages.py",
            ".github/scripts/smoke/python.py",
            "scripts/build-openssl-android.sh",
        ]
        self.assertEqual(ci.select_jobs(paths), expected())


class GitDiffSelectionTest(unittest.TestCase):
    def _git(self, repo, *args):
        return subprocess.check_output(
            ["git", *args],
            cwd=repo,
            text=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
        ).strip()

    def test_pull_request_uses_merge_base_so_main_advances_do_not_pollute_pr(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            self._git(repo, "init", "-b", "main")
            (repo / "lib/src").mkdir(parents=True)
            (repo / "rust/src").mkdir(parents=True)
            (repo / "lib/src/seekdb.c").write_text("int a = 1;\n", encoding="utf-8")
            (repo / "rust/src/lib.rs").write_text("pub fn a() {}\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "initial")

            # Branch for a Rust-only PR.
            self._git(repo, "checkout", "-b", "pr-rust")
            (repo / "rust/src/lib.rs").write_text("pub fn b() {}\n", encoding="utf-8")
            self._git(repo, "add", "rust/src/lib.rs")
            self._git(repo, "commit", "-m", "rust change")
            pr_head = self._git(repo, "rev-parse", "HEAD")

            # Advance main independently with a C change.
            self._git(repo, "checkout", "main")
            (repo / "lib/src/seekdb.c").write_text("int a = 2;\n", encoding="utf-8")
            self._git(repo, "add", "lib/src/seekdb.c")
            self._git(repo, "commit", "-m", "main c change")
            main_head = self._git(repo, "rev-parse", "HEAD")

            paths = ci.changed_files(main_head, pr_head, "pull_request", cwd=repo)
            self.assertEqual(paths, ["rust/src/lib.rs"])
            self.assertEqual(ci.select_jobs(paths), expected())

            push_paths = ci.changed_files(f"{main_head}~1", main_head, "push", cwd=repo)
            self.assertEqual(push_paths, ["lib/src/seekdb.c"])
            self.assertEqual(
                ci.select_jobs(push_paths, event_name="push"),
                expected(engine=True, test=True, node_test=True, asan_ubsan_test=True),
            )

    def test_rename_across_components_reports_both_old_and_new_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            self._git(repo, "init", "-b", "main")
            (repo / "lib/src").mkdir(parents=True)
            (repo / "docs").mkdir(parents=True)
            (repo / "lib/src/helper.c").write_text("int helper(void) { return 42; }\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "initial")
            base = self._git(repo, "rev-parse", "HEAD")

            self._git(repo, "mv", "lib/src/helper.c", "docs/helper.c")
            self._git(repo, "commit", "-m", "move file out of lib")
            head = self._git(repo, "rev-parse", "HEAD")

            paths = ci.changed_files(base, head, "pull_request", cwd=repo)
            self.assertEqual(sorted(paths), ["docs/helper.c", "lib/src/helper.c"])
            self.assertEqual(
                ci.select_jobs(paths),
                expected(
                    format_check=True,
                    engine=True,
                    test=True,
                    node_test=True,
                    asan_ubsan_test=True,
                ),
            )

    def test_missing_or_zero_base_sha_returns_none_and_command_falls_back(self):
        self.assertIsNone(ci.changed_files(ci.ZERO_SHA, "a" * 40, "push"))
        self.assertIsNone(ci.changed_files("", "a" * 40, "pull_request"))
        with tempfile.TemporaryDirectory() as temporary:
            output_file = Path(temporary) / "github_output"
            with patch.dict(
                os.environ,
                {
                    "EVENT_NAME": "push",
                    "BASE_SHA": ci.ZERO_SHA,
                    "HEAD_SHA": "a" * 40,
                    "GITHUB_OUTPUT": str(output_file),
                },
                clear=False,
            ):
                ci.select_jobs_command()
            outputs = dict(
                line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(
                outputs,
                {
                    "format_check": "false",
                    "engine": "true",
                    "test": "true",
                    "node_test": "true",
                    "macos_runtime_test": "true",
                    "asan_ubsan_test": "true",
                },
            )


if __name__ == "__main__":
    unittest.main()
