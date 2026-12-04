"""Inspect and prepare native files shipped by bindings packages."""

import os
from pathlib import Path
import re
import shutil
import struct
import subprocess


ELF = b"\x7fELF"
MACHO64 = b"\xcf\xfa\xed\xfe"
ELF_MACHINES = {62: "x86_64", 183: "aarch64"}
PE_MACHINES = {0x8664: "x86_64", 0xAA64: "aarch64"}
LINUX_LOADERS = {"x86_64": "ld-linux-x86-64.so.2", "aarch64": "ld-linux-aarch64.so.1"}
DEBUG_SECTIONS = (".debug", ".zdebug", ".stab")


def kind_of(path):
    with path.open("rb") as stream:
        magic = stream.read(4)
    if magic[:2] == b"MZ":
        return "pe"
    return {ELF: "elf", MACHO64: "macho"}.get(magic)


def native_files(root):
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            kind = kind_of(path)
            if kind is not None:
                yield path, kind


def elf_header(stream, path):
    header = stream.read(64)
    if len(header) != 64 or header[:6] != ELF + b"\x02\x01":
        raise ValueError(f"Expected little-endian ELF64: {path}")
    return header


def pe_header(stream, path):
    dos = stream.read(64)
    if len(dos) != 64 or dos[:2] != b"MZ":
        raise ValueError(f"Expected a Windows PE file: {path}")
    stream.seek(struct.unpack_from("<I", dos, 60)[0])
    header = stream.read(24)
    if len(header) != 24 or header[:4] != b"PE\0\0":
        raise ValueError(f"Invalid Windows PE signature: {path}")
    return header


def architecture(path, layout):
    if layout == "macos":
        return subprocess.check_output(["lipo", "-archs", str(path)], text=True).strip()
    with path.open("rb") as stream:
        if layout == "windows":
            return PE_MACHINES.get(struct.unpack_from("<H", pe_header(stream, path), 4)[0])
        return ELF_MACHINES.get(struct.unpack_from("<H", elf_header(stream, path), 18)[0])


def check_windows_version(path):
    with path.open("rb") as stream:
        header = pe_header(stream, path)
        optional = stream.read(min(struct.unpack_from("<H", header, 20)[0], 52))
    if len(optional) < 52 or struct.unpack_from("<H", optional)[0] != 0x20B:
        raise ValueError(f"Expected a PE32+ executable: {path}")
    if max(struct.unpack_from("<HH", optional, offset) for offset in (40, 48)) > (10, 0):
        raise ValueError(f"Windows binary exceeds the Windows 10 target: {path}")


def elf_page_size(path, *, minimum_alignment=None):
    with path.open("rb") as stream:
        header = elf_header(stream, path)
        image_type, machine = struct.unpack_from("<HH", header, 16)
        table = struct.unpack_from("<Q", header, 32)[0]
        entry_size, count = struct.unpack_from("<HH", header, 54)
        alignments = []
        for index in range(count):
            stream.seek(table + index * entry_size)
            entry = stream.read(56)
            if entry_size < 56 or len(entry) != 56:
                raise ValueError(f"Invalid ELF program header: {path}")
            kind, _, offset, address, _, _, _, alignment = struct.unpack("<IIQQQQQQ", entry)
            if kind == 1:
                if alignment and offset % alignment != address % alignment:
                    raise ValueError(f"Misaligned ELF load segment: {path}")
                alignments.append(alignment)
    if minimum_alignment is not None and (not alignments or min(alignments) < minimum_alignment):
        raise ValueError(f"ELF runtime requires {minimum_alignment // 1024} KiB LOAD alignment: {path}")
    # patchelf must keep a fixed-address executable's headers above mmap_min_addr.
    if image_type == 2:
        return 65536 if machine == 183 else 4096
    return max([4096, *alignments])


def elf_tool(name, layout):
    if layout == "android":
        directory = Path(os.environ["ANDROID_NDK_HOME"]) / "toolchains/llvm/prebuilt"
        for path in sorted(directory.glob(f"*/bin/llvm-{name}")):
            if path.is_file():
                return str(path)
        raise ValueError(f"Android NDK does not provide llvm-{name}")
    # GNU strip preserves the segment alignment of Linux files rewritten by patchelf.
    return name


def elf_output(path, layout, *arguments):
    return subprocess.check_output([elf_tool("readelf", layout), *arguments, str(path)], text=True)


def elf_imports(path, layout):
    return elf_output(path, layout, "-dW")


def version_tuple(value):
    return tuple(map(int, value.split(".")))


def check_glibc(path, baseline):
    expected = LINUX_LOADERS[architecture(path, "linux")]
    headers = elf_output(path, "linux", "-lW")
    for loader in re.findall(r"\[Requesting program interpreter: ([^\]]+)\]", headers):
        directory = "/lib64/" if expected == LINUX_LOADERS["x86_64"] else "/lib/"
        if loader != directory + expected:
            raise ValueError(f"Unexpected ELF interpreter {loader}: {path}")
    versions = elf_output(path, "linux", "--version-info", "-W")
    if re.search(r"\bName: GLIBC_[A-Za-z]", versions):
        raise ValueError(f"Unsupported glibc ABI requirement: {path}")
    for version in re.findall(r"\bGLIBC_(\d+(?:\.\d+)+)\b", versions):
        if version_tuple(version) > version_tuple(baseline):
            raise ValueError(f"{path} requires GLIBC_{version}, exceeding the {baseline} baseline")


def macho_has_debug(path):
    with path.open("rb") as stream:
        header = stream.read(32)
        if len(header) != 32 or header[:4] != MACHO64:
            raise ValueError(f"Expected a thin little-endian Mach-O64 file: {path}")
        symbols = None
        for _ in range(struct.unpack_from("<I", header, 16)[0]):
            command, size = struct.unpack("<II", stream.read(8))
            if size < 8:
                raise ValueError(f"Invalid Mach-O load command: {path}")
            payload = stream.read(size - 8)
            if command == 0x19 and payload[:16].rstrip(b"\0") == b"__DWARF":
                return True
            if command == 2:
                symbols = struct.unpack_from("<II", payload)
        if symbols:
            offset, count = symbols
            stream.seek(offset)
            for _ in range(count):
                kind = stream.read(16)[4]
                # Apple strip retains the N_OPT marker without its debug map.
                if kind & 0xE0 and kind != 0x3C:
                    return True
    return False


def has_debug(path, kind, layout):
    if kind == "macho":
        return macho_has_debug(path)
    if kind == "elf":
        names = re.findall(r"^\s*\[\s*\d+\]\s+(\.\S+)", elf_output(path, layout, "-SW"), re.MULTILINE)
        return any(name.startswith(DEBUG_SECTIONS) or name in {".symtab", ".gdb_index", ".gnu_debugdata"}
                   for name in names)
    with path.open("rb") as stream:
        header = pe_header(stream, path)
        sections = struct.unpack_from("<H", header, 6)[0]
        if struct.unpack_from("<I", header, 16)[0]:
            return True
        stream.seek(struct.unpack_from("<H", header, 20)[0], os.SEEK_CUR)
        # A CodeView reference to an external PDB is valid in a release PE.
        return any(stream.read(40)[:8].startswith((b".debug", b".zdebug", b"/")) for _ in range(sections))


def strip_file(path, kind, layout):
    if not has_debug(path, kind, layout):
        return
    if kind == "pe":
        raise ValueError(f"Windows binaries must store debug information in an external PDB: {path}")
    command = (["xcrun", "strip", "-S", "-x"] if kind == "macho" else
               [elf_tool("strip", layout), "--strip-unneeded", "--remove-section=.gnu_debugdata"])
    subprocess.run([*command, str(path)], check=True)


def verify_stripped(root, layout):
    for path in root.rglob("*"):
        if path.suffix.lower() in {".pdb", ".debug", ".dsym"}:
            raise ValueError(f"Debug symbols must be distributed separately: {path}")
    for path, kind in native_files(root):
        if has_debug(path, kind, layout):
            raise ValueError(f"Distributable contains debug information: {path}")


def check_windows_crt(path, runtime):
    output = subprocess.check_output(["dumpbin", "/nologo", "/dependents", str(path)], text=True)
    imports = set(re.findall(r"^\s+(\S+\.dll)\s*$", output.lower(), re.MULTILINE))
    debug = re.compile(r"(?:msvcp|vcruntime|concrt|vcomp|vccorlib)\d+(?:_\d+)*d(?:_\w+)?\.dll|ucrtbased\.dll")
    if any(debug.fullmatch(name) for name in imports | {path.name.lower()}):
        raise ValueError(f"Windows release packages cannot use the debug CRT: {path}")
    if runtime == "MT":
        crt = {"msvcrt.dll", "ucrtbase.dll"}
        prefixes = ("api-ms-win-crt-", "msvcp", "vcruntime", "concrt", "vcomp", "vccorlib")
        dynamic = sorted(name for name in imports | {path.name.lower()} if name in crt or name.startswith(prefixes))
        if dynamic:
            raise ValueError(f"Windows static CRT package contains dynamic CRT dependencies: {path}: {', '.join(dynamic)}")
