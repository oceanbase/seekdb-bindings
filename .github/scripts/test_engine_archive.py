#!/usr/bin/env python3
"""Exercise the bindings intake of SeekDB binary artifacts."""

import io
import json
import os
from pathlib import Path
import stat
import struct
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from engine_archive import digest, load
import package


class EngineArchiveTest(unittest.TestCase):
    commit = "a" * 40

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.unpacked = self.root / "unpacked"
        exe = bytearray(140)
        exe[:2] = b"MZ"
        struct.pack_into("<I", exe, 60, 64)
        exe[64:68] = b"PE\0\0"
        struct.pack_into("<H", exe, 68, 0x8664)
        struct.pack_into("<H", exe, 84, 52)
        struct.pack_into("<H", exe, 88, 0x20B)
        self.files = {
            "bin/seekdb.exe": bytes(exe),
            "etc/seekdb/seekdb.cnf": b"config",
            "etc/seekdb/ob_system_variable_init.json": b"{}",
            "share/seekdb/srs/default_srs_data_mysql.sql": b"SELECT 1;",
            "share/seekdb/admin/init.sql": b"SELECT 2;",
        }
        self.manifest = {
            "format": "seekdb-binary", "schema_version": 1, "version": "1.4.1",
            "source_commit": self.commit,
            "platform": {"os": "windows", "arch": "x86_64", "minimum_os": "10.0", "msvc_runtime": "MD"},
            "files": {},
        }
        for name, data in self.files.items():
            scratch = self.root / "payload"
            scratch.write_bytes(data)
            self.manifest["files"][name] = {"size": len(data), "sha256": digest(scratch)}

    def archive(self, *, tar=False, extra=None):
        source = self.root / ("seekdb-binary-fixture.tar.gz" if tar else "seekdb-binary-fixture.zip")
        files = {**self.files, "manifest.json": json.dumps(self.manifest).encode(), "SHA256SUMS": b""}
        directories = ("lib/seekdb", "libexec/seekdb")
        if tar:
            with tarfile.open(source, "w:gz") as archive:
                for name in directories:
                    member = tarfile.TarInfo(name)
                    member.type = tarfile.DIRTYPE
                    archive.addfile(member)
                for name, data in files.items():
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    member.mode = 0o755 if name.startswith("bin/") else 0o644
                    archive.addfile(member, io.BytesIO(data))
        else:
            with zipfile.ZipFile(source, "w") as archive:
                for name in directories:
                    archive.writestr(name + "/", b"")
                for name, data in files.items():
                    archive.writestr(name, data)
                if extra:
                    archive.writestr(*extra)
        source.with_name(source.name + ".sha256").write_text(f"{digest(source)}  {source.name}\n")
        return source

    def test_read_zip_and_tar_without_another_checkout(self):
        for tar in (False, True):
            with self.subTest(tar=tar):
                destination = self.root / str(tar)
                self.assertEqual(load(self.archive(tar=tar), destination), self.manifest)
                binary = destination / "bin/seekdb.exe"
                self.assertEqual(binary.read_bytes(), self.files["bin/seekdb.exe"])
                if tar and os.name != "nt":
                    self.assertTrue(binary.stat().st_mode & stat.S_IXUSR)

    def test_manifest_checksum_mismatch_leaves_no_extracted_bundle(self):
        self.files["etc/seekdb/seekdb.cnf"] = b"change"
        with self.assertRaisesRegex(ValueError, "Engine archive checksum"):
            load(self.archive(), self.unpacked)
        self.assertFalse(self.unpacked.exists())

    def test_zip_rejects_unsafe_members(self):
        link = zipfile.ZipInfo("symlink")
        link.create_system = 3
        link.external_attr = stat.S_IFLNK << 16
        for name in ("../outside", "bin/./seekdb.exe", link):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "engine archive (path|member)"):
                load(self.archive(extra=(name, b"target")), self.unpacked)
        self.assertFalse(self.unpacked.exists())

    def test_runtime_rejects_package_from_another_engine_commit(self):
        self.archive()
        with patch.object(package, "WORK", self.root), patch.dict(os.environ, {
            "BINARY_INPUT": str(self.root), "BINARY_SOURCE_COMMIT": "b" * 40,
            "PACKAGE_OS": "windows", "PACKAGE_ARCH": "x86_64",
        }):
            with self.assertRaisesRegex(ValueError, "source commit does not match"):
                package.runtime()


if __name__ == "__main__":
    unittest.main()
