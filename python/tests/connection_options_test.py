# -*- coding: utf-8 -*-
import asyncio
import os
import pathlib
import signal
import subprocess
import sys

import aiomysql
import pymysql
import pylibseekdb as seekdb
from seekdb_test import run_native_smoke_test
from test_support import temporary_directory


def print_startup_diagnostics(*db_dirs):
    for db_dir in db_dirs:
        log_path = pathlib.Path(db_dir) / "log" / "seekdb.log"
        print(f"seekdb startup diagnostics: {log_path}", file=sys.stderr)
        try:
            with log_path.open("rb") as log_file:
                log_file.seek(0, os.SEEK_END)
                log_size = log_file.tell()
                log_file.seek(max(0, log_size - 128 * 1024))
                log_tail = log_file.read().decode(errors="replace")
        except OSError as error:
            print(f"unable to read seekdb log: {error}", file=sys.stderr)
            continue

        for line in log_tail.splitlines()[-200:]:
            print(line, file=sys.stderr)


def assert_options_unavailable():
    try:
        seekdb.connection_options()
    except RuntimeError:
        return
    raise AssertionError("connection_options() succeeded without an open seekdb")


def assert_instance_closed(instance):
    for operation in (
        instance.connection_options,
        lambda: instance.connect("test"),
    ):
        try:
            operation()
        except RuntimeError as error:
            assert "closed" in str(error)
        else:
            raise AssertionError("operation succeeded on a closed seekdb instance")


def assert_tcp_options(options):
    assert set(options) == {"host", "port", "user"}
    assert options["user"] == "root"
    assert options["host"] == "127.0.0.1"
    assert 1 <= options["port"] <= 65535


def macos_run_link(run_dir):
    directory = run_dir.stat()
    device = directory.st_dev & 0xFFFFFFFF
    return pathlib.Path(f"/tmp/seekdb-{device}-{directory.st_ino}")


def cleanup_macos_links(existing_links, *db_dirs):
    for db_dir in db_dirs:
        run_dir = pathlib.Path(db_dir).resolve() / "run"
        if not run_dir.is_dir():
            continue
        link = macos_run_link(run_dir)
        if link in existing_links or not link.is_symlink():
            continue
        if link.readlink() == run_dir:
            link.unlink()


def assert_unix_socket_options(options, db_dir):
    assert set(options) == {"unix_socket", "user"}
    assert options["user"] == "root"
    endpoint = pathlib.Path(options["unix_socket"])
    socket_path = (pathlib.Path(db_dir) / "run").resolve() / "sql.sock"
    path_limit = 104 if sys.platform == "darwin" else 108
    assert len(os.fsencode(endpoint)) < path_limit
    assert endpoint.is_socket()
    assert endpoint.samefile(socket_path)

    android = hasattr(sys, "getandroidapilevel")
    socket_bytes = os.fsencode(socket_path)
    try:
        socket_bytes.decode("utf-8")
    except UnicodeDecodeError:
        use_direct_path = False
    else:
        use_direct_path = not android and len(socket_bytes) < path_limit
    if use_direct_path:
        assert endpoint == socket_path
    elif sys.platform == "darwin":
        link = macos_run_link(socket_path.parent)
        assert endpoint == link / "sql.sock"
        assert link.readlink() == socket_path.parent
    else:
        owner = "self" if android else os.getpid()
        assert endpoint.parent.parent == pathlib.Path(f"/proc/{owner}/fd")
        assert endpoint.parent.name.isdecimal()
        assert endpoint.name == "sql.sock"


def assert_platform_options(options, db_dir):
    if os.name == "nt":
        assert_tcp_options(options)
    else:
        assert_unix_socket_options(options, db_dir)


def write_marker(instance, value):
    connection = instance.connect("test", autocommit=True)
    cursor = connection.cursor()
    try:
        cursor.execute("create table instance_marker(value int)")
        cursor.execute(f"insert into instance_marker values ({value})")
    finally:
        cursor.close()
        connection.close()


def read_marker(instance):
    connection = instance.connect("test")
    cursor = connection.cursor()
    try:
        cursor.execute("select value from instance_marker")
        return cursor.fetchone()[0]
    finally:
        cursor.close()
        connection.close()


def assert_client_kill_preserves_socket(db_dir, options):
    if sys.platform == "darwin":
        link = pathlib.Path(options["unix_socket"]).parent
        link_inode = link.lstat().st_ino

    with subprocess.Popen(
        [sys.executable, __file__, "--kill-client", db_dir], stdin=subprocess.PIPE
    ) as client:
        # Record existing entries before the child opens the DB in case its PID was reused.
        pattern = f"pylibseekdb-uds-{client.pid}-*"
        before = set(pathlib.Path("/tmp").glob(pattern))
        try:
            client.communicate(input=b"open\n", timeout=30)
        except subprocess.TimeoutExpired:
            client.kill()
            raise
        assert client.returncode == -signal.SIGKILL
        added = set(pathlib.Path("/tmp").glob(pattern)) - before
        assert not added, added
    if sys.platform == "darwin":
        assert link.lstat().st_ino == link_inode
    assert_unix_socket_options(options, db_dir)


async def test_connection_options():
    assert_options_unavailable()

    with temporary_directory(prefix="pylibseekdb-multiple-instances-") as root_dir:
        long_root = pathlib.Path(root_dir)
        for index in range(4):
            long_root /= f"pylibseekdb-long-path-component-{index}"
        long_root.mkdir(parents=True)

        first_db_dir = str(long_root / "first")
        first_open_dir = str(long_root / "not-created" / ".." / "first")
        second_db_dir = str(long_root / "second")
        legacy_db_dir = str(pathlib.Path(root_dir) / "legacy")
        assert len(str(pathlib.Path(first_db_dir) / "run" / "sql.sock")) > 150
        if sys.platform == "darwin":
            existing_links = set(pathlib.Path("/tmp").glob("seekdb-*-*"))

        stop_ticker = asyncio.Event()
        ticks = 0
        first = None
        duplicate = None
        second = None
        legacy = None

        async def ticker():
            nonlocal ticks
            while not stop_ticker.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        try:
            try:
                first = await seekdb.aopen(first_open_dir)
                try:
                    duplicate, second = await asyncio.gather(
                        seekdb.aopen(first_db_dir),
                        seekdb.aopen(second_db_dir),
                    )
                except seekdb.SeekdbError:
                    print_startup_diagnostics(first_db_dir, second_db_dir)
                    raise
            finally:
                stop_ticker.set()
                await ticker_task

            assert ticks > 1, "aopen() blocked the asyncio event loop"
            assert isinstance(first, seekdb.SeekdbInstance)
            assert isinstance(second, seekdb.SeekdbInstance)
            assert first.db_dir == first_db_dir
            assert duplicate.db_dir == first_db_dir
            assert second.db_dir == second_db_dir
            assert not first.closed
            assert not duplicate.closed
            assert not second.closed

            first_options = first.connection_options()
            assert_platform_options(first_options, first_db_dir)
            assert duplicate.connection_options() == first_options
            assert seekdb.connection_options() == first_options

            duplicate.close()
            assert duplicate.closed
            assert not first.closed
            assert_platform_options(first_options, first_db_dir)

            second_options = second.connection_options()
            assert_platform_options(second_options, second_db_dir)
            if os.name == "nt":
                assert second_options["port"] != first_options["port"]
            else:
                assert second_options["unix_socket"] != first_options["unix_socket"]
            assert seekdb.connection_options() == first_options

            write_marker(first, 1)
            write_marker(second, 2)
            if os.name == "posix":
                assert_client_kill_preserves_socket(first_db_dir, first_options)
            assert read_marker(first) == 1
            assert read_marker(second) == 2

            run_native_smoke_test(first)

            sync_connection = pymysql.connect(database="test", **first_options)
            try:
                with sync_connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    assert cursor.fetchone() == (1,)
                    cursor.execute("SELECT mysql_port()")
                    expected_port = first_options["port"] if os.name == "nt" else 0
                    assert cursor.fetchone() == (expected_port,)
                    cursor.execute(
                        "SELECT SQL_PORT FROM oceanbase.V$OB_SERVER_STAT "
                        "WHERE START_SERVICE_TIME > 0 LIMIT 1"
                    )
                    assert cursor.fetchone() == (expected_port,)
            finally:
                sync_connection.close()

            pool = await aiomysql.create_pool(
                db="test", minsize=1, maxsize=1, **first_options
            )
            try:
                async with pool.acquire() as async_connection:
                    async with async_connection.cursor() as cursor:
                        await cursor.execute("SELECT 1")
                        assert await cursor.fetchone() == (1,)
            finally:
                pool.close()
                await pool.wait_closed()

            retained_connection = first.connect("test")
            retained_cursor = retained_connection.cursor()
            first.close()
            assert first.closed
            assert_instance_closed(first)
            assert_options_unavailable()
            try:
                assert_platform_options(first_options, first_db_dir)
                retained_cursor.execute("select value from instance_marker")
                assert retained_cursor.fetchone() == (1,)
            finally:
                retained_cursor.close()
                retained_connection.close()

            assert read_marker(second) == 2
            seekdb.close()
            assert not second.closed

            legacy = seekdb.open(legacy_db_dir)
            legacy_options = legacy.connection_options()
            assert_platform_options(legacy_options, legacy_db_dir)
            assert seekdb.connection_options() == legacy_options
            legacy_connection = seekdb.connect("test")
            legacy_connection.close()
            seekdb.close()
            assert legacy.closed
            assert_instance_closed(legacy)
            assert read_marker(second) == 2

            second.close()
            assert_instance_closed(second)
        finally:
            seekdb.close()
            for instance in (legacy, second, duplicate, first):
                if instance is not None:
                    instance.close()
            if sys.platform == "darwin":
                cleanup_macos_links(
                    existing_links, first_db_dir, second_db_dir, legacy_db_dir
                )

    seekdb.close()
    assert_options_unavailable()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--kill-client"]:
        input()
        instance = seekdb.open(sys.argv[2])
        assert_unix_socket_options(instance.connection_options(), sys.argv[2])
        assert read_marker(instance) == 1
        os.kill(os.getpid(), signal.SIGKILL)
    else:
        asyncio.run(test_connection_options())
