#!/usr/bin/env python3
"""Run binding CI against an existing, verified seekdb binary distribution."""

import argparse
from datetime import datetime, timezone
import fnmatch
import importlib.machinery
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import package as release

ROOT = release.ROOT
ZERO_SHA = "0" * 40

FORMAT_PATTERNS = (
    "lib/include/*.h",
    "lib/src/*.c",
    "lib/src/*.h",
    "lib/tests/*.cc",
    "lib/tests/*.h",
    "python/src/*.cc",
    "python/src/*.cpp",
    "python/src/*.h",
    "typescript/native/*.c",
)
FORMAT_CONFIG_PATHS = frozenset({
    ".clang-format",
    ".clang-format-version",
})
CI_CORE_ALL_PATHS = frozenset({
    ".github/workflows/pr-ci.yml",
    ".github/scripts/package.py",
    ".github/scripts/engine_archive.py",
    ".github/scripts/native_runtime.py",
})
SHARED_NATIVE_EXACT = frozenset({
    "CMakeLists.txt",
    "CMakePresets.json",
    ".gitmodules",
    "deps/mariadb-connector-c",
})
SHARED_NATIVE_PREFIXES = (
    "lib/",
    "deps/mariadb-connector-c/",
)
CPP_TEST_EXACT = frozenset({
    "deps/googletest",
})
CPP_TEST_PREFIXES = (
    "deps/googletest/",
)
NODE_EXTRA_EXACT = frozenset({
    "deps/openssl",
    "LICENSE",
    "NOTICE",
    "scripts/docker/bindings-manylinux.Dockerfile",
    "scripts/stage-license-bundle.py",
})
NODE_EXTRA_PREFIXES = (
    "deps/openssl/",
    "licenses/",
)
IGNORED_EXACT = frozenset({
    "README.md",
    "README_CN.md",
    "CONTRIBUTING.md",
    ".gitignore",
    ".github/pull_request_template.md",
    ".github/workflows/rust-binding.yml",
    ".github/workflows/publish-rust.yml",
    ".github/workflows/android-smoke.yml",
    ".github/workflows/package.yml",
    ".github/workflows/publish-npm.yml",
    ".github/workflows/publish-pypi.yml",
    ".github/workflows/release.yml",
    ".github/scripts/android_container.py",
    ".github/scripts/publish_registry.py",
    ".github/scripts/release.py",
    ".github/scripts/smoke_android.py",
    ".github/scripts/smoke_packages.py",
    ".github/scripts/test_engine_archive.py",
    ".github/scripts/test_package_versions.py",
    ".github/scripts/test_ci_selection.py",
    "cmake/android-arm64-toolchain.cmake",
    "cmake/mingw-w64-x86_64-toolchain.cmake",
    "licenses/README.md",
    "scripts/build-libseekdb-package.sh",
    "scripts/build-openssl-android.sh",
    "scripts/build-pylibseekdb-wheel.sh",
    "scripts/build-seekdb-glibc228.sh",
    "scripts/docker/libseekdb-manylinux.Dockerfile",
    "scripts/lib/container-runtime.sh",
    "scripts/requirements-wheel-build.txt",
    "scripts/verify-wheel.sh",
})
IGNORED_PREFIXES = (
    "rust/",
    "android/",
    "java/",
    "docs/",
    ".agents/",
    ".github/ISSUE_TEMPLATE/",
    ".github/scripts/smoke/",
)


def normalize_repo_path(path):
    normalized = path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def select_jobs(paths, *, event_name="pull_request", fallback_all=False):
    is_pr = event_name == "pull_request"
    selected = {
        "format_check": False,
        "test": False,
        "node_test": False,
        "macos_runtime_test": False,
        "asan_ubsan_test": False,
    }
    if fallback_all:
        selected.update(
            format_check=is_pr,
            test=True,
            node_test=True,
            macos_runtime_test=True,
            asan_ubsan_test=True,
        )
        selected["engine"] = True
        return selected

    for raw_path in paths:
        path = normalize_repo_path(raw_path)
        if not path:
            continue

        matched = False
        if is_pr and (
            any(fnmatch.fnmatchcase(path, pattern) for pattern in FORMAT_PATTERNS)
            or path in FORMAT_CONFIG_PATHS
            or path in (".github/workflows/pr-ci.yml", ".github/scripts/ci.py")
        ):
            selected["format_check"] = True

        if path in FORMAT_CONFIG_PATHS:
            matched = True

        if path in CI_CORE_ALL_PATHS:
            selected["test"] = True
            selected["node_test"] = True
            selected["macos_runtime_test"] = True
            selected["asan_ubsan_test"] = True
            matched = True
        elif path == ".github/scripts/ci.py":
            selected["test"] = True
            selected["node_test"] = True
            selected["asan_ubsan_test"] = True
            matched = True
        elif path == ".github/scripts/test_macos_runtime.py":
            selected["macos_runtime_test"] = True
            matched = True
        elif path in IGNORED_EXACT or path.startswith(IGNORED_PREFIXES):
            matched = True
        elif path in SHARED_NATIVE_EXACT or path.startswith(SHARED_NATIVE_PREFIXES):
            selected["test"] = True
            selected["node_test"] = True
            selected["asan_ubsan_test"] = True
            matched = True
        elif path in CPP_TEST_EXACT or path.startswith(CPP_TEST_PREFIXES):
            selected["test"] = True
            selected["asan_ubsan_test"] = True
            matched = True
        elif path == "python/CMakeLists.txt":
            selected["test"] = True
            selected["asan_ubsan_test"] = True
            matched = True
        elif path == "python/pyproject.toml":
            selected["test"] = True
            selected["node_test"] = True
            matched = True
        elif path.startswith("python/"):
            selected["test"] = True
            matched = True
        elif path == "typescript/scripts/macos-runtime.mjs":
            selected["node_test"] = True
            selected["macos_runtime_test"] = True
            matched = True
        elif path.startswith("typescript/"):
            selected["node_test"] = True
            matched = True
        elif path in NODE_EXTRA_EXACT or path.startswith(NODE_EXTRA_PREFIXES):
            selected["node_test"] = True
            matched = True

        if not matched:
            # Fail safe for newly introduced root/shared files so CI never silently skips them.
            selected["test"] = True
            selected["node_test"] = True
            selected["macos_runtime_test"] = True
            selected["asan_ubsan_test"] = True
            if is_pr:
                selected["format_check"] = True

    selected["engine"] = (
        selected["test"] or selected["node_test"] or selected["asan_ubsan_test"]
    )
    return selected


def changed_files(base_sha, head_sha, event_name, *, cwd=ROOT):
    if not base_sha or not head_sha or base_sha == ZERO_SHA:
        return None
    ranges = (
        [f"{base_sha}...{head_sha}", f"{base_sha}..{head_sha}"]
        if event_name == "pull_request"
        else [f"{base_sha}..{head_sha}"]
    )
    for spec in ranges:
        result = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", "-z", spec],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            raw = result.stdout.decode("utf-8", errors="surrogateescape")
            return [entry for entry in raw.split("\0") if entry]
    return None


def select_jobs_command():
    event_name = os.environ.get("EVENT_NAME") or os.environ.get("GITHUB_EVENT_NAME") or "pull_request"
    base_sha = os.environ.get("BASE_SHA", "").strip()
    head_sha = os.environ.get("HEAD_SHA", "").strip()
    paths = changed_files(base_sha, head_sha, event_name)
    if paths is None:
        print(
            f"Unable to compute git diff for event={event_name} base={base_sha!r} head={head_sha!r}; "
            "falling back to running all applicable CI jobs.",
            flush=True,
        )
        selection = select_jobs([], event_name=event_name, fallback_all=True)
    else:
        print(f"Changed files ({len(paths)}):", flush=True)
        for path in paths:
            print(f"  {path}", flush=True)
        selection = select_jobs(paths, event_name=event_name)
    for key in ("format_check", "engine", "test", "node_test", "macos_runtime_test", "asan_ubsan_test"):
        release.output(key, "true" if selection[key] else "false")


def select_engine():
    repository = os.environ["BINARY_REPOSITORY"]
    workflow = "repos/%s/actions/workflows/package.yml/runs" % repository
    runs = release.api(workflow + "?branch=master&event=workflow_dispatch&status=success&per_page=100")
    artifact = "binary-linux-x86_64-glibc2.28"
    for source in runs["workflow_runs"]:
        artifacts = release.api("repos/%s/actions/runs/%s/artifacts?per_page=100" % (repository, source["id"]))
        if any(item["name"] == artifact and not item["expired"] for item in artifacts["artifacts"]):
            release.output("run_id", str(source["id"]))
            release.output("artifact", artifact)
            release.output("source_commit", source["head_sha"])
            release.output("dependency_key", release.dependency_key())
            release.output("timestamp", datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
            print("Reusing " + source["html_url"], flush=True)
            return
    raise ValueError("No unexpired %s from a successful master packaging run; run Package seekdb for Linux x86_64/glibc 2.28 first" % artifact)


def sdk_directory():
    return Path(os.environ["RUNNER_TEMP"]) / "seekdb-test-sdk"


def prepare_runtime():
    release.WORK = Path(os.environ["RUNNER_TEMP"]) / "seekdb-input"
    release.WORK.mkdir()
    engine, _, metadata = release.runtime()
    prefix = sdk_directory()
    release.stage_engine(engine, prefix)
    shutil.copytree(ROOT / "lib/include", prefix / "include")
    release.repair_native(prefix / "lib")
    metadata["purpose"] = "binding-ci"
    release.write_json(prefix / "BUILD-INFO.json", metadata)
    # Keep the relative library/resource layout beside the freshly built driver.
    shutil.copytree(prefix, (ROOT / os.environ["BUILD_DIR"]).parent)
    release.run([prefix / "lib/seekdb", "-V"])
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as stream:
        stream.write("SEEKDB_BIN=" + str(prefix / "lib/seekdb") + "\n")


def python_tests():
    # Package the debug driver under test together with the complete engine SDK.
    prefix = sdk_directory()
    shutil.copy2(ROOT / os.environ["BUILD_DIR"] / "libseekdb.so", prefix / "lib/libseekdb.so")
    release.run([sys.executable, "-m", "pip", "install", "--no-build-isolation",
                 "-Ccmake.define.SEEKDB_SDK_DIR=" + str(prefix), ROOT / "python"])
    for test in sorted((ROOT / "python/tests").glob("*_test.py")):
        release.run([sys.executable, test])


def python_contract():
    build = ROOT / os.environ["BUILD_DIR"]
    candidates = {path for suffix in importlib.machinery.EXTENSION_SUFFIXES
                  for path in build.glob("pylibseekdb*" + suffix)}
    if len(candidates) != 1:
        raise ValueError("Expected one built Python extension: " + repr(candidates))
    extension, = candidates
    with tempfile.TemporaryDirectory() as temporary:
        package = Path(temporary) / "pylibseekdb"
        package.mkdir()
        shutil.copy2(ROOT / "python/pylibseekdb/__init__.py", package / "__init__.py")
        shutil.copy2(extension, package / extension.name)
        shutil.copy2(build / "libseekdb.so", package / "libseekdb.so")
        sys.path.insert(0, temporary)
        import pylibseekdb
        assert issubclass(pylibseekdb.SeekdbError, RuntimeError)
        for name in ("SeekdbError", "Connection", "Cursor"):
            cls = getattr(pylibseekdb, name)
            assert cls.__module__ == "pylibseekdb"
            assert str(cls) == "<class 'pylibseekdb.%s'>" % name


def pure_c():
    build = ROOT / os.environ["BUILD_DIR"]
    library = build / "libseekdb.so"
    if not library.is_file() or not (build / "libseekdb_driver.so").is_symlink():
        raise ValueError("Missing C driver or its compatibility symlink")
    dynamic = subprocess.check_output(["readelf", "-d", str(library)], text=True)
    if re.search(r"NEEDED.*lib(?:std)?c\+\+", dynamic):
        raise ValueError("libseekdb must not depend on a C++ runtime: " + dynamic)
    print("C driver has no C++ runtime dependency")


def main():
    commands = {"select-jobs": select_jobs_command, "select-engine": select_engine, "runtime": prepare_runtime,
                "python-tests": python_tests, "python-contract": python_contract, "pure-c": pure_c}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=commands)
    commands[parser.parse_args().command]()


if __name__ == "__main__":
    main()
