#!/usr/bin/env python3
"""Check version selection and the metadata written to package archives."""

import json
import os
from pathlib import Path
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import zipfile

import package
from release import verify_bundle
from smoke_packages import verify_jar_version


class PackageVersionsTest(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {
            **dict.fromkeys(package.VERSION_ENV, ""), "PACKAGE_OS": "linux", "PACKAGE_COMPONENT": "all",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_blank_inputs_keep_source_and_engine_versions(self):
        versions = package.package_versions("1.4.0.0")
        python = tomllib.loads((package.ROOT / "python/pyproject.toml").read_text())
        npm = json.loads((package.ROOT / "typescript/package.json").read_text())
        self.assertEqual(versions["python"], python["project"]["version"])
        self.assertEqual(versions["node"], npm["version"])
        for component in ("sdk", "java", "android"):
            self.assertEqual(versions[component], "1.4.0.0")

    def test_common_version_and_independent_overrides(self):
        os.environ.update(PACKAGE_VERSION="1.4.1", PACKAGE_PYTHON_VERSION="1.4.0.post3",
                          PACKAGE_NODE_VERSION="2.0.0-rc.1", PACKAGE_ANDROID_VERSION="3.0.0")
        self.assertEqual(package.package_versions("1.4.0.0"), {
            "sdk": "1.4.1", "python": "1.4.0.post3", "node": "2.0.0-rc.1",
            "java": "1.4.1", "android": "3.0.0",
        })

    def test_python_prerelease_is_normalized_for_metadata(self):
        os.environ["PACKAGE_VERSION"] = "1.5.0-rc.1"
        versions = package.package_versions("1.4.0.0")
        self.assertEqual(versions["python"], "1.5.0rc1")
        self.assertEqual(versions["node"], "1.5.0-rc.1")

    def test_component_version_does_not_change_other_defaults(self):
        os.environ["PACKAGE_JAVA_VERSION"] = "2.0.0"
        versions = package.package_versions("1.4.0.0")
        self.assertEqual(versions["java"], "2.0.0")
        self.assertEqual(versions["sdk"], "1.4.0.0")
        self.assertEqual(versions["android"], "1.4.0.0")
        self.assertEqual(versions["node"], json.loads((package.ROOT / "typescript/package.json").read_text())["version"])

    def test_python_only_version_is_valid_for_android_sdk(self):
        os.environ.update(PACKAGE_OS="android", PACKAGE_VERSION="1.4.0.post3")
        self.assertEqual(package.package_versions("1.4.0.0")["android"], "1.4.0.post3")

    def test_version_cannot_escape_archive_directory(self):
        os.environ["PACKAGE_SDK_VERSION"] = "1.0/../outside"
        with self.assertRaisesRegex(ValueError, "Invalid sdk package version"):
            package.package_versions("1.4.0.0")

    def test_python_project_restored_after_build_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "python/pyproject.toml"
            project.parent.mkdir()
            original = b'[project]\nname = "example"\nversion = "0.1.0"\n'
            project.write_bytes(original)
            with patch.object(package, "ROOT", root):
                with self.assertRaisesRegex(RuntimeError, "build failed"):
                    with package.python_project_version("1.4.0.post3"):
                        self.assertEqual(tomllib.loads(project.read_text())["project"]["version"], "1.4.0.post3")
                        raise RuntimeError("build failed")
            self.assertEqual(project.read_bytes(), original)

    def test_python_override_preserves_crlf_checkout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "python/pyproject.toml"
            project.parent.mkdir()
            original = b'[project]\r\nname = "example"\r\nversion = "0.1.0"\r\n'
            project.write_bytes(original)
            with patch.object(package, "ROOT", root):
                with package.python_project_version("1.4.0.post3"):
                    self.assertEqual(project.read_bytes(), original.replace(b"0.1.0", b"1.4.0.post3"))
                    self.assertEqual(tomllib.loads(project.read_text())["project"]["version"], "1.4.0.post3")
            self.assertEqual(project.read_bytes(), original)

    def test_archives_keep_engine_identity_with_independent_versions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            metadata = {"engine_version": "1.4.0.0", "package_versions": {"sdk": "2.0.0", "java": "3.0.0"},
                        "target": "linux-x86_64-glibc2.28", "built_at": "20261121T000000Z",
                        "seekdb_commit": "a" * 40, "bindings_commit": "b" * 40}
            with patch.object(package, "DIST", root):
                for kind, component in (("libseekdb", "sdk"), ("seekdb-java", "java")):
                    prefix = root / component
                    prefix.mkdir()
                    archive = package.archive(prefix, kind, metadata, component)
                    self.assertTrue(archive.name.startswith(kind + "-" + metadata["package_versions"][component] + "-"))
                    with tarfile.open(archive) as stream:
                        actual = json.load(stream.extractfile("BUILD-INFO.json"))
                    self.assertEqual(actual["engine_version"], "1.4.0.0")
                    self.assertEqual(actual["package_versions"], metadata["package_versions"])
                    self.assertEqual(actual["seekdb_commit"], "a" * 40)


class WindowsReleaseRuntimeTest(unittest.TestCase):
    def verify(self, target, binding_runtime, engine_runtime):
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package.write_json(root / (target + "-provenance.json"), {
                "bindings_commit": commit, "target": target,
                "msvc_runtime": binding_runtime, "engine_platform": {"msvc_runtime": engine_runtime},
                "package_versions": dict.fromkeys(package.VERSION_COMPONENTS, "1.4.1"),
            })
            package.write_json(root / (target + "-smoke.json"), {
                "target": target, "status": "passed", "source_commit": commit, "packages": ["sdk"],
            })
            (root / ("libseekdb-1.4.1-" + target + "-fixture.tar.gz")).write_bytes(b"fixture")
            for path in list(root.iterdir()):
                path.with_name(path.name + ".sha256").write_text(package.digest(path) + "  " + path.name + "\n")
            return verify_bundle(root, "windows-x86_64", commit)

    def test_release_accepts_mt_bundle(self):
        _, _, components, _ = self.verify("windows-x86_64-mt", "MT", "MT")
        self.assertEqual(components, ["sdk"])

    def test_release_rejects_md_bundle_and_mismatched_provenance(self):
        for suffix, binding, engine in (("md", "MD", "MD"), ("mt", "MT", "MD"), ("mt", None, "MT")):
            with self.subTest(suffix=suffix, binding=binding, engine=engine):
                with self.assertRaisesRegex(ValueError, "Windows release requires MT"):
                    self.verify("windows-x86_64-" + suffix, binding, engine)


class JarVersionsTest(unittest.TestCase):
    def verify(self, manifest, expected):
        with tempfile.TemporaryDirectory() as temporary:
            jar = Path(temporary) / "classes.jar"
            with zipfile.ZipFile(jar, "w") as stream:
                stream.writestr("META-INF/MANIFEST.MF", manifest)
            verify_jar_version(jar, expected)

    def test_short_version(self):
        self.verify(b"Manifest-Version: 1.0\r\nImplementation-Version: 1.4.3\r\n\r\n", "1.4.3")

    def test_folded_long_version(self):
        version = "1.4.0-rc.20261123.sha.4d2f8282d67b57074e71578f92b0bdd8a091aac3"
        header = b"Implementation-Version: " + version.encode()
        self.verify(b"Manifest-Version: 1.0\r\n" + header[:72] + b"\r\n " + header[72:] + b"\r\n\r\n", version)

    def test_folded_utf8_and_case_insensitive_header(self):
        self.verify(b"Manifest-Version: 1.0\nimplementation-version: 1.4.0-\xe4\n \xb8\xad\n\n", "1.4.0-中")

    def test_reject_version_prefix(self):
        with self.assertRaisesRegex(ValueError, "version mismatch"):
            self.verify(b"Manifest-Version: 1.0\rImplementation-Version: 1.4.30\r\r", "1.4.3")

    def test_entry_attribute_cannot_replace_main_version(self):
        with self.assertRaisesRegex(ValueError, "version mismatch"):
            self.verify(b"Manifest-Version: 1.0\r\n\r\nName: example.class\r\n"
                        b"Implementation-Version: 1.4.3\r\n\r\n", "1.4.3")


if __name__ == "__main__":
    unittest.main()
