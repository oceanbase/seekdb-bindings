"""Read the SeekDB binary-distribution format consumed by bindings."""

import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile

from native_runtime import architecture, check_windows_version, version_tuple


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def archive_path(name):
    if not isinstance(name, str) or re.search(r'[\\:"<>|?*\x00-\x1f]', name):
        raise ValueError(f"Invalid engine archive path: {name!r}")
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or any(
            part == ".." or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
            for part in path.parts)):
        raise ValueError(f"Invalid engine archive path: {name!r}")
    return path


def unpack(source, root):
    seen = set()

    def target_for(name):
        path = archive_path(name)
        if path in seen:
            raise ValueError(f"Duplicate engine archive member: {name}")
        seen.add(path)
        return root / path

    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as archive:
            for member in archive.infolist():
                path = target_for(member.filename)
                directory = member.is_dir()
                mode = stat.S_IFMT(member.external_attr >> 16)
                if mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
                    raise ValueError(f"Unsupported engine archive member: {member.filename}")
                if directory:
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as content, path.open("xb") as target:
                        shutil.copyfileobj(content, target)
    else:
        with tarfile.open(source, "r:*") as archive:
            for member in archive:
                path = target_for(member.name)
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as content, path.open("xb") as target:
                        shutil.copyfileobj(content, target)
                    path.chmod(member.mode & 0o777)
                else:
                    raise ValueError(f"Unsupported engine archive member: {member.name}")


def validate_manifest(root, manifest):
    if (not isinstance(manifest, dict) or manifest.get("format") != "seekdb-binary"
            or manifest.get("schema_version") != 1):
        raise ValueError("Unsupported engine archive manifest")
    for field, pattern in (("version", r"[0-9A-Za-z.+~_]+"), ("source_commit", r"[0-9a-f]{40}")):
        if not isinstance(manifest.get(field), str) or not re.fullmatch(pattern, manifest[field]):
            raise ValueError(f"Invalid engine archive {field}")
    platform = manifest.get("platform")
    if (not isinstance(platform, dict) or platform.get("os") not in ("linux", "macos", "windows", "android")
            or platform.get("arch") not in ("x86_64", "aarch64", "arm64")):
        raise ValueError("Unsupported engine archive platform")
    layout = platform["os"]
    if layout == "windows" and (platform.get("msvc_runtime") not in ("MD", "MT")
                                or platform.get("minimum_os") != "10.0"):
        raise ValueError("Invalid Windows engine archive runtime or minimum OS")
    if layout == "android" and platform.get("minimum_api") != 26:
        raise ValueError("Android engine archive requires minimum_api=26")
    if layout in ("linux", "macos"):
        version = platform.get("glibc" if layout == "linux" else "minimum_os")
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
            raise ValueError(f"Invalid {layout} engine archive baseline")
        if layout == "macos" and version_tuple(version) > (15, 0):
            raise ValueError("Engine archive requires a newer macOS deployment target")

    files = manifest.get("files")
    if not isinstance(files, dict):
        raise ValueError("Engine archive requires a file manifest")
    payload = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if payload != set(files) | {"manifest.json", "SHA256SUMS"}:
        raise ValueError("Engine archive contains unlisted or missing files")
    for name, info in files.items():
        path = root / archive_path(name)
        if (not isinstance(info, dict) or not isinstance(info.get("size"), int)
                or not isinstance(info.get("sha256"), str) or path.stat().st_size != info["size"]
                or digest(path) != info["sha256"]):
            raise ValueError(f"Engine archive checksum or size mismatch: {name}")

    executable = root / ("bin/seekdb.exe" if layout == "windows" else "bin/seekdb")
    if not executable.is_file() or architecture(executable, layout) != platform.get("arch"):
        raise ValueError("Engine executable architecture does not match the manifest")
    if layout == "windows":
        for binary in [executable, *sorted(executable.parent.glob("*.dll"))]:
            if architecture(binary, layout) != platform["arch"]:
                raise ValueError(f"Invalid engine runtime architecture: {binary}")
            check_windows_version(binary)
    for relative in ("lib/seekdb", "libexec/seekdb"):
        if not (root / relative).is_dir():
            raise ValueError(f"Missing engine archive directory: {relative}")
    for relative in ("share/seekdb/srs/default_srs_data_mysql.sql", "etc/seekdb/seekdb.cnf",
                     "etc/seekdb/ob_system_variable_init.json"):
        if relative not in files:
            raise ValueError(f"Missing engine archive resource: {relative}")
    if not any(PurePosixPath(name).parent.as_posix() == "share/seekdb/admin" and name.endswith(".sql")
               for name in files):
        raise ValueError("Engine archive has no generated SQL resources")


def load(source, destination):
    """Extract and verify the producer's archive without executing its tooling."""
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        root = Path(temporary) / "engine"
        root.mkdir()
        unpack(source, root)
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        validate_manifest(root, manifest)
        root.rename(destination)
    return manifest
