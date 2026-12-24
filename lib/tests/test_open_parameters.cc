// Regression test for issue #44: seekdb_open accepts user-provided parameters
// on first init. Parameters are passed as a NULL-terminated key/value array.
// Ordinary server parameters use the same first-init gate as #26, while port
// and mysql_port_mode are operational settings passed on every spawn.

#include <gtest/gtest.h>

#include "port.h"
#include "seekdb/seekdb.h"
#include "seekdb_internal.h"
#include "test_utils.h"

#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <string>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

namespace fs = std::filesystem;
using namespace std::chrono_literals;

namespace {

std::string read_parameter(SeekdbConnection c, const std::string &name)
{
    const std::string sql = "SHOW PARAMETERS LIKE '" + name + "'";
    SeekdbResult r = nullptr;
    if (seekdb_query(c, sql.c_str(), (int64_t)sql.size(), &r) != SEEKDB_SUCCESS) {
        if (r)
            seekdb_result_free(r);
        return "";
    }

    int64_t ncol = 0;
    seekdb_result_column_count(r, &ncol);
    int64_t name_idx = -1, value_idx = -1;
    for (int64_t i = 0; i < ncol; ++i) {
        const char *cn = nullptr;
        if (seekdb_result_column_name(r, i, &cn) == SEEKDB_SUCCESS && cn) {
            if (std::strcmp(cn, "name") == 0)
                name_idx = i;
            if (std::strcmp(cn, "value") == 0)
                value_idx = i;
        }
    }

    std::string out;
    if (value_idx >= 0) {
        while (seekdb_result_next(r) == SEEKDB_SUCCESS) {
            if (name_idx >= 0) {
                const char *nd = nullptr;
                size_t nl = 0;
                int nn = 0;
                if (seekdb_result_get_str(r, name_idx, &nd, &nl, &nn) == SEEKDB_SUCCESS && nd &&
                    std::string(nd, nl) != name) {
                    continue;
                }
            }
            const char *vd = nullptr;
            size_t vl = 0;
            int vn = 0;
            if (seekdb_result_get_str(r, value_idx, &vd, &vl, &vn) == SEEKDB_SUCCESS && vd) {
                out.assign(vd, vl);
                break;
            }
        }
    }

    seekdb_result_free(r);
    return out;
}

std::string read_string_scalar(SeekdbConnection c, const char *sql)
{
    SeekdbResult r = nullptr;
    if (seekdb_query(c, sql, (int64_t)std::strlen(sql), &r) != SEEKDB_SUCCESS)
        return "";

    std::string out;
    if (seekdb_result_next(r) == SEEKDB_SUCCESS) {
        const char *data = nullptr;
        size_t len = 0;
        int is_null = 0;
        if (seekdb_result_get_str(r, 0, &data, &len, &is_null) == SEEKDB_SUCCESS && !is_null &&
            data) {
            out.assign(data, len);
        }
    }
    seekdb_result_free(r);
    return out;
}

void shutdown_server(SeekdbHandle h, int64_t pid)
{
    seekdb_close(h);
    terminate_process(pid, /*graceful=*/0);

    bool reaped = false;
    const auto ddl = std::chrono::steady_clock::now() + 30s;
    while (std::chrono::steady_clock::now() < ddl) {
        int status = 0;
        pid_t r = waitpid((pid_t)pid, &status, WNOHANG);
        if (r == (pid_t)pid || (r == -1 && errno == ECHILD)) {
            reaped = true;
            break;
        }
        std::this_thread::sleep_for(100ms);
    }
    ASSERT_TRUE(reaped) << "spawned server (pid " << pid << ") did not exit within 30s of SIGKILL";
}

class OpenParameters : public ::testing::Test {
  protected:
    std::string db_dir_;

    void SetUp() override
    {
        const char *bin = std::getenv("SEEKDB_BIN");
        ASSERT_NE(bin, nullptr) << "set SEEKDB_BIN to the seekdb binary";
        ASSERT_TRUE(fs::exists(bin));

        db_dir_ = make_per_test_db_dir(SEEKDB_TEST_DATA_ROOT);
        fs::create_directories(db_dir_);
    }
};

TEST_F(OpenParameters, RejectsOddParameterCount)
{
    const char *bad[] = {"memory_budget", "10G", "only_key", NULL};
    SeekdbHandle h = nullptr;
    EXPECT_EQ(seekdb_open(db_dir_.c_str(), bad, &h), SEEKDB_INVALID_ARGUMENT);
    EXPECT_EQ(h, nullptr);
}

TEST_F(OpenParameters, RejectsMysqlPortServerParameter)
{
    const char *bad[] = {"mysql_port", "3306", NULL};
    SeekdbHandle h = nullptr;
    EXPECT_EQ(seekdb_open(db_dir_.c_str(), bad, &h), SEEKDB_INVALID_ARGUMENT);
    EXPECT_EQ(h, nullptr);
}

#ifndef _WIN32
// Older libstdc++ versions reject socket nodes in filesystem::equivalent.
static void expect_same_socket(const fs::path &endpoint, const fs::path &socket_path)
{
    struct stat actual, expected;
    ASSERT_EQ(stat(endpoint.c_str(), &actual), 0) << endpoint;
    ASSERT_EQ(stat(socket_path.c_str(), &expected), 0) << socket_path;
    EXPECT_TRUE(S_ISSOCK(actual.st_mode));
    EXPECT_EQ(actual.st_dev, expected.st_dev);
    EXPECT_EQ(actual.st_ino, expected.st_ino);
}

#ifdef __APPLE__
static fs::path macos_socket_link(const fs::path &run_dir)
{
    struct stat directory = {};
    EXPECT_EQ(stat(run_dir.c_str(), &directory), 0);
    return "/tmp/seekdb-" + std::to_string(static_cast<unsigned>(directory.st_dev)) + "-" +
           std::to_string(directory.st_ino);
}

TEST_F(OpenParameters, RejectsConflictingSocketLinks)
{
    const auto database = fs::canonical(db_dir_) / std::string(110, 'a');
    const auto run_dir = database / "run";
    fs::create_directories(run_dir);
    const auto link = macos_socket_link(run_dir);
    const auto expect_rejection = [&] {
        SeekdbHandle handle = nullptr;
        EXPECT_EQ(seekdb_open(database.c_str(), nullptr, &handle), SEEKDB_INTERNAL_ERROR);
        EXPECT_EQ(handle, nullptr);
        EXPECT_NE(std::strstr(seekdb_last_open_error(), link.c_str()), nullptr);
        if (handle)
            seekdb_close(handle);
    };

    ASSERT_TRUE(fs::create_directory(link));
    expect_rejection();
    ASSERT_TRUE(fs::is_directory(fs::symlink_status(link)));
    ASSERT_TRUE(fs::remove(link));

    // The intermediate link resolves to the right directory but could be retargeted.
    const auto intermediate = database / "indirect";
    fs::create_directory_symlink(run_dir, intermediate);
    for (const auto &other : {database, database / "missing", intermediate}) {
        fs::create_directory_symlink(other, link);
        expect_rejection();
        ASSERT_EQ(fs::read_symlink(link), other);
        ASSERT_TRUE(fs::remove(link));
    }

    // An existing file named "run" must not cause a persistent link to a file.
    ASSERT_TRUE(fs::remove(run_dir));
    ASSERT_TRUE(std::ofstream(run_dir).good());
    const auto file_link = macos_socket_link(run_dir);
    SeekdbHandle handle = nullptr;
    EXPECT_EQ(seekdb_open(database.c_str(), nullptr, &handle), SEEKDB_INTERNAL_ERROR);
    EXPECT_EQ(handle, nullptr);
    EXPECT_TRUE(fs::is_regular_file(run_dir));
    EXPECT_FALSE(fs::exists(fs::symlink_status(file_link)));
}
#endif

#if defined(__linux__) && !defined(__ANDROID__)
TEST_F(OpenParameters, NonUtf8Path)
{
    const fs::path root = fs::canonical(db_dir_);
    // Keep the database path valid UTF-8. Only the resolved
    // socket directory needs to contain a non-UTF-8 filename for this test.
    const auto target = root / "run-\xff";
    fs::create_directory(target);
    fs::create_directory_symlink(target, root / "run");
    ASSERT_LT((target / "sql.sock").string().size(), sizeof(sockaddr_un::sun_path));

    SeekdbHandle handle = nullptr;
    ASSERT_EQ(seekdb_open(root.c_str(), nullptr, &handle), SEEKDB_SUCCESS)
        << seekdb_last_open_error();
    const auto *impl = static_cast<SeekdbHandleImpl *>(handle);
    EXPECT_EQ(std::string(impl->sock_path).rfind("/proc/", 0), 0U);
    expect_same_socket(impl->sock_path, target / "sql.sock");
    shutdown_server(handle, impl->spawned_pid);
}
#endif

TEST_F(OpenParameters, SocketPathLimit)
{
    // The connector reserves one byte for the terminator.
    const size_t capacity = sizeof(sockaddr_un::sun_path);
    const fs::path root = fs::canonical(db_dir_);
    for (const size_t length : {capacity - 1, capacity}) {
        const size_t overhead = root.string().size() + std::strlen("//run/sql.sock");
        ASSERT_LT(overhead, length);
        const std::string prefix = u8"库";
        ASSERT_GE(length - overhead, prefix.size());
        const auto database = root / (prefix + std::string(length - overhead - prefix.size(), 'a'));
        const auto socket_path = database / "run/sql.sock";
        ASSERT_EQ(socket_path.string().size(), length);

        SeekdbHandle handle = nullptr;
        ASSERT_EQ(seekdb_open(database.c_str(), nullptr, &handle), SEEKDB_SUCCESS)
            << seekdb_last_open_error();
        const auto *impl = static_cast<SeekdbHandleImpl *>(handle);
        const std::string endpoint = impl->sock_path;
#ifdef __ANDROID__
        EXPECT_NE(endpoint, socket_path.string());
#else
        EXPECT_EQ(endpoint == socket_path.string(), length < capacity);
#endif
        EXPECT_LT(endpoint.size(), capacity);
        expect_same_socket(endpoint, socket_path);
        shutdown_server(handle, impl->spawned_pid);
#ifdef __APPLE__
        if (length == capacity) {
            const auto link = macos_socket_link(database / "run");
            ASSERT_EQ(fs::read_symlink(link), database / "run");
            EXPECT_TRUE(fs::remove(link));
        }
#endif
    }
}

TEST_F(OpenParameters, UsesShortUnixSocketPathForLongDatabasePath)
{
    fs::path long_db_dir = db_dir_;
    for (int i = 0; i < 4; ++i) {
        long_db_dir /= "pylibseekdb-long-path-component-" + std::to_string(i);
    }
    fs::create_directories(long_db_dir);
    ASSERT_GT((long_db_dir / "run/sql.sock").string().size(), 150U);

    SeekdbHandle h = nullptr;
    ASSERT_EQ(seekdb_open(long_db_dir.string().c_str(), nullptr, &h), SEEKDB_SUCCESS);
    ASSERT_NE(h, nullptr);

    auto *impl = (SeekdbHandleImpl *)h;
    ASSERT_NE(impl->sock_path, nullptr);
    const int64_t pid = impl->spawned_pid;
    ASSERT_GT(pid, 0);

    const fs::path endpoint = impl->sock_path;
    EXPECT_LT(endpoint.string().size(), sizeof(sockaddr_un::sun_path));
    expect_same_socket(endpoint, long_db_dir / "run/sql.sock");
#ifdef __ANDROID__
    EXPECT_EQ(endpoint.string().rfind("/proc/self/fd/", 0), 0U);
#elif defined(__linux__)
    const std::string prefix = "/proc/" + std::to_string(getpid()) + "/fd/";
    EXPECT_EQ(endpoint.string().rfind(prefix, 0), 0U);
#elif defined(__APPLE__)
    const auto run_dir = fs::canonical(long_db_dir / "run");
    const auto link = macos_socket_link(run_dir);
    EXPECT_EQ(endpoint, link / "sql.sock");
    ASSERT_EQ(fs::read_symlink(link), run_dir);
    struct stat original = {};
    ASSERT_EQ(lstat(link.c_str(), &original), 0);
    EXPECT_EQ(original.st_uid, geteuid());
#endif
    EXPECT_EQ(impl->host[0], '\0');
    EXPECT_EQ(impl->port, 0);
    EXPECT_EQ(impl->server_uuid[0], '\0');

    SeekdbConnectionOptions options = {};
    ASSERT_EQ(seekdb_connection_options(h, &options), SEEKDB_SUCCESS);
    EXPECT_STREQ(options.transport, SEEKDB_CONNECTION_TRANSPORT_UNIX_SOCKET);
    EXPECT_EQ(options.host, nullptr);
    EXPECT_EQ(options.port, 0U);
    ASSERT_NE(options.unix_socket, nullptr);
    EXPECT_STREQ(options.unix_socket, impl->sock_path);
    EXPECT_EQ(options.named_pipe, nullptr);

    SeekdbConnection c = nullptr;
    ASSERT_EQ(seekdb_connect(h, "test", true, &c), SEEKDB_SUCCESS);
    SeekdbResult query_result = nullptr;
    ASSERT_EQ(seekdb_query(c, "SELECT 1", 8, &query_result), SEEKDB_SUCCESS);
    ASSERT_EQ(seekdb_result_next(query_result), SEEKDB_SUCCESS);
    seekdb_result_free(query_result);
    seekdb_disconnect(c);

    shutdown_server(h, pid);
#ifdef __linux__
    // The descriptor may already have been reused for an unrelated file.
    std::error_code error;
    EXPECT_FALSE(fs::equivalent(endpoint.parent_path(), long_db_dir / "run", error));
#elif defined(__APPLE__)
    // Reopening must reuse the link even when the engine replaces sql.sock.
    ASSERT_EQ(seekdb_open(long_db_dir.c_str(), nullptr, &h), SEEKDB_SUCCESS)
        << seekdb_last_open_error();
    impl = static_cast<SeekdbHandleImpl *>(h);
    EXPECT_STREQ(impl->sock_path, endpoint.c_str());
    expect_same_socket(endpoint, run_dir / "sql.sock");
    shutdown_server(h, impl->spawned_pid);
    struct stat reused = {};
    ASSERT_EQ(lstat(link.c_str(), &reused), 0);
    EXPECT_EQ(reused.st_ino, original.st_ino);
    ASSERT_EQ(fs::read_symlink(link), run_dir);
    EXPECT_TRUE(fs::remove(link));
#endif
    EXPECT_TRUE(fs::is_directory(long_db_dir / "run"));
}
#endif // !_WIN32

TEST_F(OpenParameters, DefaultModeDisablesTcpAndStillSeedsServerParameters)
{
    const char *parameters[] = {"port", "0", NULL};

    SeekdbHandle h = nullptr;
    ASSERT_EQ(seekdb_open(db_dir_.c_str(), parameters, &h), SEEKDB_SUCCESS);
    ASSERT_NE(h, nullptr);
    auto *impl = (SeekdbHandleImpl *)h;
    const int64_t pid = impl->spawned_pid;
    ASSERT_GT(pid, 0);
    ASSERT_EQ(impl->host[0], '\0');
    ASSERT_EQ(impl->port, 0);
    ASSERT_EQ(impl->server_uuid[0], '\0');

    SeekdbConnectionOptions options = {};
    ASSERT_EQ(seekdb_connection_options(h, &options), SEEKDB_SUCCESS);
    EXPECT_STREQ(options.transport, SEEKDB_CONNECTION_TRANSPORT_UNIX_SOCKET);
    EXPECT_EQ(options.host, nullptr);
    EXPECT_EQ(options.port, 0U);
    EXPECT_STREQ(options.unix_socket, impl->sock_path);
    EXPECT_EQ(options.named_pipe, nullptr);
    EXPECT_STREQ(options.user, "root");

    SeekdbConnection c = nullptr;
    ASSERT_EQ(seekdb_connect(h, nullptr, true, &c), SEEKDB_SUCCESS);

    EXPECT_EQ(read_string_scalar(c, "SELECT mysql_port()"), "0");
    EXPECT_EQ(read_string_scalar(c, "SELECT SQL_PORT FROM oceanbase.V$OB_SERVER_STAT "
                                    "WHERE START_SERVICE_TIME > 0 LIMIT 1"),
              "0");

    const std::string mysql_port_mode = read_parameter(c, "mysql_port_mode");
    ASSERT_FALSE(mysql_port_mode.empty()) << "could not read mysql_port_mode";
    EXPECT_NE(mysql_port_mode.find("disabled"), std::string::npos);

    const std::string memory_budget = read_parameter(c, "memory_budget");
    ASSERT_FALSE(memory_budget.empty()) << "could not read memory_budget";
    EXPECT_NE(memory_budget.find("1G"), std::string::npos)
        << "expected default memory_budget=1G when only port is provided, got '" << memory_budget
        << "'";

    seekdb_disconnect(c);
    shutdown_server(h, pid);
}

TEST_F(OpenParameters, PartialUserParametersStillSeedDefaults)
{
    const char *parameters[] = {"memory_budget", "10G", NULL};

    SeekdbHandle h = nullptr;
    ASSERT_EQ(seekdb_open(db_dir_.c_str(), parameters, &h), SEEKDB_SUCCESS);
    ASSERT_NE(h, nullptr);
    const int64_t pid = ((SeekdbHandleImpl *)h)->spawned_pid;
    ASSERT_GT(pid, 0);

    SeekdbConnection c = nullptr;
    ASSERT_EQ(seekdb_connect(h, nullptr, true, &c), SEEKDB_SUCCESS);

    const std::string memory_budget = read_parameter(c, "memory_budget");
    ASSERT_FALSE(memory_budget.empty()) << "could not read memory_budget";
    EXPECT_NE(memory_budget.find("10G"), std::string::npos)
        << "expected user memory_budget=10G, got '" << memory_budget << "'";

    const std::string log_disk_size = read_parameter(c, "log_disk_size");
    ASSERT_FALSE(log_disk_size.empty()) << "could not read log_disk_size";
    EXPECT_NE(log_disk_size.find("2G"), std::string::npos)
        << "expected default log_disk_size=2G when omitted, got '" << log_disk_size << "'";

    seekdb_disconnect(c);
    shutdown_server(h, pid);
}

TEST_F(OpenParameters, SeedsUserProvidedParametersOnFirstInit)
{
    const char *parameters[] = {
        "mysql_port_mode", "DISABLED", "port", "12345", "memory_budget", "10G",
        "log_disk_size",   "4G",       NULL};

    SeekdbHandle h = nullptr;
    ASSERT_EQ(seekdb_open(db_dir_.c_str(), parameters, &h), SEEKDB_SUCCESS);
    ASSERT_NE(h, nullptr);
    const int64_t pid = ((SeekdbHandleImpl *)h)->spawned_pid;
    ASSERT_GT(pid, 0);

    SeekdbConnection c = nullptr;
    ASSERT_EQ(seekdb_connect(h, nullptr, true, &c), SEEKDB_SUCCESS);

    const std::string memory_budget = read_parameter(c, "memory_budget");
    ASSERT_FALSE(memory_budget.empty()) << "could not read memory_budget";
    EXPECT_NE(memory_budget.find("10G"), std::string::npos)
        << "expected memory_budget to include 10G, got '" << memory_budget << "'";

    const std::string log_disk_size = read_parameter(c, "log_disk_size");
    ASSERT_FALSE(log_disk_size.empty()) << "could not read log_disk_size";
    EXPECT_NE(log_disk_size.find("4G"), std::string::npos)
        << "expected log_disk_size to include 4G, got '" << log_disk_size << "'";

    const std::string mysql_port_mode = read_parameter(c, "mysql_port_mode");
    ASSERT_FALSE(mysql_port_mode.empty()) << "could not read mysql_port_mode";
    EXPECT_NE(mysql_port_mode.find("DISABLED"), std::string::npos)
        << "bindings unexpectedly normalized mysql_port_mode: '" << mysql_port_mode << "'";

    const std::string mysql_port = read_parameter(c, "mysql_port");
    ASSERT_FALSE(mysql_port.empty()) << "could not read mysql_port";
    EXPECT_NE(mysql_port.find("12345"), std::string::npos)
        << "expected --port to reach the server unchanged, got '" << mysql_port << "'";

    seekdb_disconnect(c);
    shutdown_server(h, pid);
}

} // namespace
