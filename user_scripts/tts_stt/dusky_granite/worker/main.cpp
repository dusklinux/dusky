// Native Granite Speech 5.0 470M TurboCTC worker over transcribe.cpp v0.5.2.
// IPC: NDJSON over AF_UNIX SOCK_STREAM socketpair with SCM_RIGHTS spool fd.

#include "transcribe.h"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <fstream>
#include <limits>
#include <poll.h>
#include <signal.h>
#include <sstream>
#include <string>
#include <string_view>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <thread>
#include <unordered_map>
#include <unistd.h>
#include <vector>

namespace {

constexpr int SAMPLE_RATE = 16000;
constexpr size_t BYTES_PER_SAMPLE = 2;
constexpr uint64_t MIN_GPU_VRAM_BYTES = 1536ULL * 1024ULL * 1024ULL;
constexpr int DEFAULT_MAX_CHUNK_SECONDS = 30;
constexpr double QUIET_RMS_THRESHOLD_SQ = 300.0 * 300.0;
constexpr size_t QUIET_FRAME_SAMPLES = 320;  // 20 ms at 16 kHz
constexpr size_t QUIET_WINDOW_FRAMES = 6;    // 120 ms quiet window

// --- Minimal JSON serialization & flat-object parsing -----------------------

std::string json_escape(std::string_view input) {
    std::string out;
    out.reserve(input.size() + 8);
    for (unsigned char c : input) {
        switch (c) {
            case '"':  out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b";  break;
            case '\f': out += "\\f";  break;
            case '\n': out += "\\n";  break;
            case '\r': out += "\\r";  break;
            case '\t': out += "\\t";  break;
            default:
                if (c < 0x20) {
                    char buf[7];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned int>(c));
                    out += buf;
                } else {
                    out.push_back(static_cast<char>(c));
                }
                break;
        }
    }
    return out;
}

std::string json_str(std::string_view s) {
    return "\"" + json_escape(s) + "\"";
}

struct JsonVal {
    enum Kind { Null, Bool, Number, String, Other } kind = Null;
    std::string str;
    double num = 0.0;
    bool boolean = false;
};

using JsonObject = std::unordered_map<std::string, JsonVal>;

struct JsonParser {
    const std::string &src;
    size_t pos = 0;

    void skip_ws() {
        while (pos < src.size() &&
               (src[pos] == ' ' || src[pos] == '\t' || src[pos] == '\r' || src[pos] == '\n')) {
            ++pos;
        }
    }

    static void append_utf8(std::string &out, uint32_t cp) {
        if (cp <= 0x7F) {
            out.push_back(static_cast<char>(cp));
        } else if (cp <= 0x7FF) {
            out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else if (cp <= 0xFFFF) {
            out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else {
            out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        }
    }

    bool parse_hex4(uint32_t &out) {
        if (pos + 4 > src.size()) return false;
        uint32_t val = 0;
        for (int i = 0; i < 4; ++i) {
            char c = src[pos++];
            val <<= 4;
            if (c >= '0' && c <= '9') val |= static_cast<uint32_t>(c - '0');
            else if (c >= 'a' && c <= 'f') val |= static_cast<uint32_t>(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') val |= static_cast<uint32_t>(c - 'A' + 10);
            else return false;
        }
        out = val;
        return true;
    }

    bool parse_string(std::string &out) {
        skip_ws();
        if (pos >= src.size() || src[pos] != '"') return false;
        ++pos;
        out.clear();
        while (pos < src.size()) {
            char c = src[pos++];
            if (c == '"') return true;
            if (c == '\\') {
                if (pos >= src.size()) return false;
                char esc = src[pos++];
                switch (esc) {
                    case '"':  out.push_back('"');  break;
                    case '\\': out.push_back('\\'); break;
                    case '/':  out.push_back('/');  break;
                    case 'b':  out.push_back('\b'); break;
                    case 'f':  out.push_back('\f'); break;
                    case 'n':  out.push_back('\n'); break;
                    case 'r':  out.push_back('\r'); break;
                    case 't':  out.push_back('\t'); break;
                    case 'u': {
                        uint32_t cp = 0;
                        if (!parse_hex4(cp)) return false;
                        if (cp >= 0xD800 && cp <= 0xDBFF &&
                            pos + 2 <= src.size() && src[pos] == '\\' && src[pos + 1] == 'u') {
                            pos += 2;
                            uint32_t low = 0;
                            if (!parse_hex4(low)) return false;
                            if (low >= 0xDC00 && low <= 0xDFFF) {
                                cp = 0x10000 + (((cp - 0xD800) << 10) | (low - 0xDC00));
                            }
                        }
                        append_utf8(out, cp);
                        break;
                    }
                    default:
                        return false;
                }
            } else {
                out.push_back(c);
            }
        }
        return false;
    }

    bool skip_nested() {
        skip_ws();
        if (pos >= src.size()) return false;
        char open = src[pos++];
        char close = (open == '{') ? '}' : ']';
        int depth = 1;
        while (pos < src.size() && depth > 0) {
            char c = src[pos];
            if (c == '"') {
                std::string dummy;
                if (!parse_string(dummy)) return false;
                continue;
            }
            ++pos;
            if (c == open) ++depth;
            else if (c == close) --depth;
        }
        return depth == 0;
    }

    bool parse_value(JsonVal &val) {
        skip_ws();
        if (pos >= src.size()) return false;
        char c = src[pos];
        if (c == '"') {
            val.kind = JsonVal::String;
            return parse_string(val.str);
        }
        if (c == '{' || c == '[') {
            val.kind = JsonVal::Other;
            return skip_nested();
        }
        if (src.compare(pos, 4, "true") == 0) {
            pos += 4;
            val.kind = JsonVal::Bool;
            val.boolean = true;
            return true;
        }
        if (src.compare(pos, 5, "false") == 0) {
            pos += 5;
            val.kind = JsonVal::Bool;
            val.boolean = false;
            return true;
        }
        if (src.compare(pos, 4, "null") == 0) {
            pos += 4;
            val.kind = JsonVal::Null;
            return true;
        }
        if (c == '-' || (c >= '0' && c <= '9')) {
            const char *start = src.c_str() + pos;
            char *end = nullptr;
            val.num = std::strtod(start, &end);
            if (end == start) return false;
            pos = static_cast<size_t>(end - src.c_str());
            val.kind = JsonVal::Number;
            return true;
        }
        return false;
    }

    bool parse_object(JsonObject &obj) {
        skip_ws();
        if (pos >= src.size() || src[pos] != '{') return false;
        ++pos;
        skip_ws();
        if (pos < src.size() && src[pos] == '}') {
            ++pos;
            return true;
        }
        while (pos < src.size()) {
            std::string key;
            if (!parse_string(key)) return false;
            skip_ws();
            if (pos >= src.size() || src[pos] != ':') return false;
            ++pos;
            JsonVal val;
            if (!parse_value(val)) return false;
            obj[std::move(key)] = std::move(val);
            skip_ws();
            if (pos >= src.size()) return false;
            if (src[pos] == ',') {
                ++pos;
                continue;
            }
            if (src[pos] == '}') {
                ++pos;
                return true;
            }
            return false;
        }
        return false;
    }
};

bool parse_json_object(const std::string &text, JsonObject &out) {
    JsonParser p{text, 0};
    if (!p.parse_object(out)) return false;
    p.skip_ws();
    return p.pos == text.size();
}

std::string get_str(const JsonObject &obj, const char *key, const std::string &fallback = "") {
    auto it = obj.find(key);
    if (it != obj.end() && it->second.kind == JsonVal::String) {
        return it->second.str;
    }
    return fallback;
}

int64_t get_i64(const JsonObject &obj, const char *key, int64_t fallback = 0) {
    auto it = obj.find(key);
    if (it != obj.end() && it->second.kind == JsonVal::Number) {
        return static_cast<int64_t>(it->second.num);
    }
    return fallback;
}

// --- Logging & helpers ------------------------------------------------------

void log_callback(transcribe_log_level level, const char *msg, void *) {
    if (!msg) return;
    if (level == TRANSCRIBE_LOG_LEVEL_ERROR || level == TRANSCRIBE_LOG_LEVEL_WARN) {
        const char *tag = (level == TRANSCRIBE_LOG_LEVEL_ERROR) ? "ERROR" : "WARN";
        std::fprintf(stderr, "dusky_worker [%s]: %s", tag, msg);
        size_t len = std::strlen(msg);
        if (len == 0 || msg[len - 1] != '\n') {
            std::fputc('\n', stderr);
        }
        std::fflush(stderr);
    }
}

std::string to_lower_ascii(std::string_view sv) {
    std::string out(sv.size(), '\0');
    for (size_t i = 0; i < sv.size(); ++i) {
        out[i] = static_cast<char>(std::tolower(static_cast<unsigned char>(sv[i])));
    }
    return out;
}

std::string normalize_pci_bdf(std::string_view raw) {
    std::string lower = to_lower_ascii(raw);
    if (lower.rfind("0000:", 0) == 0 && lower.size() > 5) {
        return lower.substr(5);
    }
    return lower;
}

bool is_auto_token(std::string_view raw) {
    std::string lower = to_lower_ascii(raw);
    return lower.empty() || lower == "auto" || lower == "none" || lower == "null";
}

std::string normalize_backend_name(std::string_view raw) {
    std::string lower = to_lower_ascii(raw);
    if (lower.rfind("vulkan", 0) == 0) return "vulkan";
    if (lower.rfind("cpu", 0) == 0) return "cpu";
    return lower;
}

bool is_all_digits(std::string_view sv) {
    if (sv.empty()) return false;
    for (char c : sv) {
        if (c < '0' || c > '9') return false;
    }
    return true;
}

const char *device_type_name(transcribe_device_type dt) {
    switch (dt) {
        case TRANSCRIBE_DEVICE_TYPE_CPU:   return "cpu";
        case TRANSCRIBE_DEVICE_TYPE_GPU:   return "gpu";
        case TRANSCRIBE_DEVICE_TYPE_IGPU:  return "igpu";
        case TRANSCRIBE_DEVICE_TYPE_ACCEL: return "accel";
    }
    return "unknown";
}

// Strip all occurrences of Granite's literal <|nospeech|> silence control token
// and normalize surrounding whitespace.
std::string strip_nospeech(const char *raw) {
    if (!raw || raw[0] == '\0') return "";
    static constexpr std::string_view kToken = "<|nospeech|>";
    std::string cleaned;
    std::string_view sv(raw);
    cleaned.reserve(sv.size());

    size_t pos = 0;
    while (pos < sv.size()) {
        size_t hit = sv.find(kToken, pos);
        if (hit == std::string_view::npos) {
            cleaned.append(sv.substr(pos));
            break;
        }
        cleaned.append(sv.substr(pos, hit - pos));
        pos = hit + kToken.size();
    }

    // Trim leading/trailing whitespace and collapse multi-space seams left by removal.
    std::string out;
    out.reserve(cleaned.size());
    bool in_space = true;
    for (char c : cleaned) {
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
            if (!in_space) {
                out.push_back(' ');
                in_space = true;
            }
        } else {
            out.push_back(c);
            in_space = false;
        }
    }
    if (!out.empty() && out.back() == ' ') {
        out.pop_back();
    }
    return out;
}

// Prefer a 120 ms quiet window in the trailing 3 seconds; if continuous speech
// never drops below the quiet threshold, split at the minimum-energy 120 ms window.
size_t find_chunk_boundary(const int16_t *pcm, size_t count) {
    const size_t tail_samples = std::min(count, static_cast<size_t>(3 * SAMPLE_RATE));
    const size_t start = count - tail_samples;
    const size_t n_frames = tail_samples / QUIET_FRAME_SAMPLES;
    if (n_frames < QUIET_WINDOW_FRAMES) {
        return count;
    }

    std::vector<double> power(n_frames, 0.0);
    for (size_t f = 0; f < n_frames; ++f) {
        const int16_t *frame_ptr = pcm + start + f * QUIET_FRAME_SAMPLES;
        double acc = 0.0;
        for (size_t i = 0; i < QUIET_FRAME_SAMPLES; ++i) {
            double v = static_cast<double>(frame_ptr[i]);
            acc += v * v;
        }
        power[f] = acc / static_cast<double>(QUIET_FRAME_SAMPLES);
    }

    const size_t n_windows = n_frames - QUIET_WINDOW_FRAMES + 1;
    int64_t last_quiet = -1;
    size_t min_energy_idx = n_windows - 1;
    double min_energy = std::numeric_limits<double>::infinity();

    double window_sum = 0.0;
    for (size_t i = 0; i < QUIET_WINDOW_FRAMES; ++i) {
        window_sum += power[i];
    }
    for (size_t w = 0; w < n_windows; ++w) {
        double avg = window_sum / static_cast<double>(QUIET_WINDOW_FRAMES);
        if (avg < QUIET_RMS_THRESHOLD_SQ) {
            last_quiet = static_cast<int64_t>(w);
        }
        if (avg < min_energy) {
            min_energy = avg;
            min_energy_idx = w;
        }
        if (w + QUIET_WINDOW_FRAMES < n_frames) {
            window_sum += power[w + QUIET_WINDOW_FRAMES] - power[w];
        }
    }

    const size_t chosen = (last_quiet >= 0) ? static_cast<size_t>(last_quiet) : min_energy_idx;
    const size_t cut = start + (chosen + QUIET_WINDOW_FRAMES / 2) * QUIET_FRAME_SAMPLES;
    return (cut > 0 && cut <= count) ? cut : count;
}

bool pread_exact(int fd, void *buf, size_t count, off_t offset) {
    uint8_t *dst = static_cast<uint8_t *>(buf);
    size_t done = 0;
    while (done < count) {
        ssize_t n = ::pread(fd, dst + done, count - done, offset + static_cast<off_t>(done));
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) {
            return false;
        }
        done += static_cast<size_t>(n);
    }
    return true;
}

// --- Socket IPC (NDJSON over AF_UNIX SOCK_STREAM + SCM_RIGHTS) --------------

bool send_all(int fd, const void *buf, size_t len) {
    const uint8_t *src = static_cast<const uint8_t *>(buf);
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = ::send(fd, src + sent, len - sent, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        sent += static_cast<size_t>(n);
    }
    return true;
}

bool send_json_line(int fd, const std::string &json) {
    std::string wire = json;
    wire.push_back('\n');
    return send_all(fd, wire.data(), wire.size());
}

struct StreamReader {
    int fd;
    std::string buf;
    int pending_fd = -1;

    ~StreamReader() {
        if (pending_fd >= 0) {
            ::close(pending_fd);
            pending_fd = -1;
        }
    }

    bool read_line(std::string &out_line, int &out_fd) {
        out_line.clear();
        out_fd = -1;
        while (true) {
            size_t nl = buf.find('\n');
            if (nl != std::string::npos) {
                out_line = buf.substr(0, nl);
                buf.erase(0, nl + 1);
                out_fd = pending_fd;
                pending_fd = -1;
                return true;
            }

            char chunk[4096];
            struct iovec iov{};
            iov.iov_base = chunk;
            iov.iov_len = sizeof(chunk);

            union {
                char buf[CMSG_SPACE(sizeof(int) * 4)];
                struct cmsghdr align;
            } control{};

            struct msghdr msg{};
            msg.msg_iov = &iov;
            msg.msg_iovlen = 1;
            msg.msg_control = control.buf;
            msg.msg_controllen = sizeof(control.buf);

            ssize_t n = ::recvmsg(fd, &msg, MSG_CMSG_CLOEXEC);
            if (n < 0) {
                if (errno == EINTR) continue;
                return false;
            }

            for (struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg); cmsg != nullptr;
                 cmsg = CMSG_NXTHDR(&msg, cmsg)) {
                if (cmsg->cmsg_level == SOL_SOCKET && cmsg->cmsg_type == SCM_RIGHTS) {
                    size_t data_len = cmsg->cmsg_len - CMSG_LEN(0);
                    size_t count = data_len / sizeof(int);
                    const int *fds = reinterpret_cast<const int *>(CMSG_DATA(cmsg));
                    for (size_t i = 0; i < count; ++i) {
                        if (pending_fd < 0) {
                            pending_fd = fds[i];
                        } else {
                            ::close(fds[i]);
                        }
                    }
                }
            }

            if (n == 0) {
                if (!buf.empty()) {
                    out_line = std::move(buf);
                    buf.clear();
                    out_fd = pending_fd;
                    pending_fd = -1;
                    return true;
                }
                return false;
            }

            buf.append(chunk, static_cast<size_t>(n));
        }
    }
};

// --- Runtime engine wrapper -------------------------------------------------

struct WorkerConfig {
    std::string model_path;
    std::string backend = "auto";  // auto | gpu | cpu
    std::string gpu_device;        // optional PCI bus id, UUID, name, or ordinal
    std::string module_dir;        // optional ggml backend dir (empty = libtranscribe dir)
    int max_chunk_seconds = DEFAULT_MAX_CHUNK_SECONDS;
    int threads = 0;
    int sock_fd = -1;
    pid_t expected_ppid = 0;
    bool self_test = false;
};

struct VulkanCandidate {
    transcribe_device_t handle = nullptr;
    transcribe_device_info info{};
    int vulkan_index = 0;
};

struct LoadedEngine {
    struct transcribe_session *session = nullptr;
    std::string actual_backend = "cpu";
    std::string device_name;
    std::string device_description;
    std::string device_type = "cpu";
    std::string device_id;
    std::string device_uuid;
    uint64_t memory_total_mib = 0;
    std::string arch;
    std::string variant;
    bool pin_english = false;
    size_t max_chunk_samples = DEFAULT_MAX_CHUNK_SECONDS * SAMPLE_RATE;

    ~LoadedEngine() {
        if (session) {
            transcribe_session_free(session);
            session = nullptr;
        }
    }
};

transcribe_device_t select_vulkan_device(const std::string &requested, std::string &err) {
    int count = transcribe_device_count();
    std::vector<VulkanCandidate> candidates;
    int vk_idx = 0;
    for (int i = 0; i < count; ++i) {
        transcribe_device_t dev = transcribe_device_get(i);
        if (!dev) continue;
        struct transcribe_device_info info;
        transcribe_device_info_init(&info);
        if (transcribe_device_get_info(dev, &info) != TRANSCRIBE_OK) continue;
        if (!info.kind || std::strcmp(info.kind, "vulkan") != 0) continue;
        candidates.push_back(VulkanCandidate{dev, info, vk_idx++});
    }

    if (candidates.empty()) {
        err = "No Vulkan compute device registered";
        return nullptr;
    }

    if (!is_auto_token(requested)) {
        std::string needle = to_lower_ascii(requested);
        std::string needle_bdf = normalize_pci_bdf(requested);
        for (const auto &c : candidates) {
            if (c.info.device_uuid && to_lower_ascii(c.info.device_uuid) == needle) return c.handle;
            if (c.info.device_id && *c.info.device_id &&
                (to_lower_ascii(c.info.device_id) == needle ||
                 normalize_pci_bdf(c.info.device_id) == needle_bdf)) {
                return c.handle;
            }
            if (c.info.name && to_lower_ascii(c.info.name) == needle) return c.handle;
        }
        if (is_all_digits(requested)) {
            int idx = std::atoi(requested.c_str());
            if (idx >= 0 && static_cast<size_t>(idx) < candidates.size()) {
                return candidates[static_cast<size_t>(idx)].handle;
            }
        }
        // Under scoped VK_DRIVER_FILES, drivers omitting VK_EXT_pci_bus_info leave
        // device_id empty while exposing exactly the target vendor physical device.
        if (candidates.size() == 1 &&
            (!candidates[0].info.device_id || candidates[0].info.device_id[0] == '\0')) {
            return candidates[0].handle;
        }
        err = "Requested Vulkan device not found: " + requested;
        return nullptr;
    }

    // Automatic selection: require >= 1536 MiB VRAM for discrete GPUs (2 GiB dGPU safe);
    // integrated GPUs with shared RAM may report smaller carved-out heaps.
    std::vector<VulkanCandidate> eligible;
    for (const auto &c : candidates) {
        if (c.info.device_type != TRANSCRIBE_DEVICE_TYPE_GPU &&
            c.info.device_type != TRANSCRIBE_DEVICE_TYPE_IGPU) {
            continue;
        }
        if (c.info.device_type == TRANSCRIBE_DEVICE_TYPE_GPU &&
            c.info.memory_total > 0 &&
            c.info.memory_total < MIN_GPU_VRAM_BYTES) {
            continue;
        }
        eligible.push_back(c);
    }

    if (eligible.empty()) {
        err = "No Vulkan GPU meets minimum memory requirements";
        return nullptr;
    }

    std::stable_sort(eligible.begin(), eligible.end(),
                     [](const VulkanCandidate &a, const VulkanCandidate &b) {
                         const int tier_a = (a.info.device_type == TRANSCRIBE_DEVICE_TYPE_GPU) ? 0 : 1;
                         const int tier_b = (b.info.device_type == TRANSCRIBE_DEVICE_TYPE_GPU) ? 0 : 1;
                         if (tier_a != tier_b) return tier_a < tier_b;
                         return a.info.memory_total > b.info.memory_total;
                     });

    return eligible.front().handle;
}

bool load_engine(const WorkerConfig &cfg, LoadedEngine &eng, std::string &err) {
    struct transcribe_backend_init_params bp;
    transcribe_backend_init_params_init(&bp);
    bp.artifact_dir = cfg.module_dir.empty() ? nullptr : cfg.module_dir.c_str();
    bp.allowed_backends = (cfg.backend == "cpu")
        ? TRANSCRIBE_BACKEND_MASK_CPU
        : (TRANSCRIBE_BACKEND_MASK_CPU | TRANSCRIBE_BACKEND_MASK_VULKAN);

    transcribe_status st = transcribe_init_backends_ex(&bp);
    if (st != TRANSCRIBE_OK) {
        err = std::string("transcribe_init_backends_ex failed: ") + transcribe_status_string(st);
        return false;
    }

    struct transcribe_model_load_params lp;
    transcribe_model_load_params_init(&lp);

    if (cfg.backend == "cpu") {
        lp.backend = TRANSCRIBE_BACKEND_CPU;
        lp.device = nullptr;
    } else {
        std::string dev_err;
        transcribe_device_t vk_dev = select_vulkan_device(cfg.gpu_device, dev_err);
        if (vk_dev != nullptr) {
            lp.backend = TRANSCRIBE_BACKEND_VULKAN;
            lp.device = vk_dev;
        } else if (cfg.backend == "gpu") {
            err = dev_err;
            return false;
        } else {
            // Standalone auto mode: gracefully drop to CPU when no Vulkan GPU qualifies.
            lp.backend = TRANSCRIBE_BACKEND_CPU;
            lp.device = nullptr;
        }
    }

    struct transcribe_session_params sp;
    transcribe_session_params_init(&sp);
    sp.n_threads = cfg.threads;
    sp.kv_type = TRANSCRIBE_KV_TYPE_AUTO;
    sp.n_ctx = 0;

    st = transcribe_open(cfg.model_path.c_str(), &lp, &sp, &eng.session);
    if (st != TRANSCRIBE_OK && cfg.backend == "auto" && lp.backend == TRANSCRIBE_BACKEND_VULKAN) {
        std::fprintf(stderr, "dusky_worker [WARN]: Vulkan model load failed (%s); falling back to CPU\n",
                     transcribe_status_string(st));
        lp.backend = TRANSCRIBE_BACKEND_CPU;
        lp.device = nullptr;
        st = transcribe_open(cfg.model_path.c_str(), &lp, &sp, &eng.session);
    }
    if (st != TRANSCRIBE_OK || !eng.session) {
        err = std::string("transcribe_open failed: ") + transcribe_status_string(st);
        return false;
    }

    const struct transcribe_model *model = transcribe_get_model(eng.session);
    if (!model || (transcribe_model_roles(model) & TRANSCRIBE_ROLE_ASR) == 0) {
        err = "Loaded GGUF model does not support the ASR role";
        return false;
    }

    const char *arch = transcribe_model_arch_string(model);
    const char *variant = transcribe_model_variant_string(model);
    eng.arch = arch ? arch : "";
    eng.variant = variant ? variant : "";

    std::string bound_kind;
    transcribe_device_t bound_dev = transcribe_model_device(model);
    if (bound_dev) {
        struct transcribe_device_info info;
        transcribe_device_info_init(&info);
        if (transcribe_device_get_info(bound_dev, &info) == TRANSCRIBE_OK) {
            if (info.kind && info.kind[0] != '\0') bound_kind = normalize_backend_name(info.kind);
            if (info.name) eng.device_name = info.name;
            if (info.description) eng.device_description = info.description;
            eng.device_type = device_type_name(info.device_type);
            if (info.device_id) eng.device_id = info.device_id;
            if (info.device_uuid) eng.device_uuid = info.device_uuid;
            eng.memory_total_mib = info.memory_total / (1024ULL * 1024ULL);
        }
    }

    const char *be = transcribe_model_backend(model);
    eng.actual_backend = !bound_kind.empty() ? bound_kind : normalize_backend_name(be ? be : "cpu");
    if (cfg.backend == "gpu" && eng.actual_backend != "vulkan") {
        err = "Requested Vulkan GPU backend, but model bound to: " +
              std::string(be && be[0] ? be : eng.actual_backend.c_str());
        return false;
    }

    struct transcribe_capabilities caps;
    transcribe_capabilities_init(&caps);
    if (transcribe_model_get_capabilities(model, &caps) == TRANSCRIBE_OK) {
        if (caps.languages && caps.n_languages > 0) {
            for (int i = 0; i < caps.n_languages; ++i) {
                if (caps.languages[i] && std::strcmp(caps.languages[i], "en") == 0) {
                    eng.pin_english = true;
                    break;
                }
            }
        }
    }

    struct transcribe_session_limits limits;
    transcribe_session_limits_init(&limits);
    int64_t effective_limit_ms = 0;
    if (transcribe_session_get_limits(eng.session, &limits) == TRANSCRIBE_OK &&
        limits.effective_max_audio_ms > 0) {
        effective_limit_ms = limits.effective_max_audio_ms;
    } else if (caps.max_audio_ms > 0) {
        effective_limit_ms = caps.max_audio_ms;
    }

    int64_t chunk_ms = static_cast<int64_t>(std::max(5, cfg.max_chunk_seconds)) * 1000;
    if (effective_limit_ms > 0) {
        int64_t safe_ms = (effective_limit_ms > 5000)
            ? (effective_limit_ms - 1000)
            : (effective_limit_ms * 9 / 10);
        chunk_ms = std::min(chunk_ms, std::max<int64_t>(5000, safe_ms));
    }
    eng.max_chunk_samples = static_cast<size_t>((chunk_ms * SAMPLE_RATE) / 1000);
    return true;
}

struct transcribe_run_params make_run_params(const LoadedEngine &eng) {
    struct transcribe_run_params rp;
    transcribe_run_params_init(&rp);
    rp.task = TRANSCRIBE_TASK_TRANSCRIBE;
    rp.timestamps = TRANSCRIBE_TIMESTAMPS_NONE;
    rp.pnc = TRANSCRIBE_PNC_MODE_DEFAULT;
    rp.itn = TRANSCRIBE_ITN_MODE_DEFAULT;
    rp.diarize = TRANSCRIBE_DIARIZE_MODE_DEFAULT;
    rp.language = eng.pin_english ? "en" : nullptr;
    rp.keep_special_tags = false;
    return rp;
}

bool warmup_gpu(LoadedEngine &eng, std::string &err) {
    if (eng.actual_backend != "vulkan") {
        return true;
    }
    std::vector<float> silence(SAMPLE_RATE, 0.0f);
    struct transcribe_run_params rp = make_run_params(eng);
    transcribe_status st = transcribe_run(eng.session, silence.data(),
                                          static_cast<int>(silence.size()), &rp);
    if (st != TRANSCRIBE_OK && st != TRANSCRIBE_ERR_INPUT_TOO_SHORT) {
        err = std::string("Vulkan warmup failed: ") + transcribe_status_string(st);
        return false;
    }
    return true;
}

std::string build_device_fields(const LoadedEngine &eng) {
    std::ostringstream os;
    os << "\"hardware\":" << json_str(eng.actual_backend == "vulkan" ? "gpu" : "cpu")
       << ",\"backend\":" << json_str(eng.actual_backend)
       << ",\"device\":" << json_str(eng.device_description.empty() ? eng.device_name : eng.device_description)
       << ",\"device_type\":" << json_str(eng.device_type)
       << ",\"device_id\":" << json_str(eng.device_id)
       << ",\"device_uuid\":" << json_str(eng.device_uuid)
       << ",\"memory_total_mib\":" << eng.memory_total_mib
       << ",\"arch\":" << json_str(eng.arch)
       << ",\"variant\":" << json_str(eng.variant)
       << ",\"pin_english\":" << (eng.pin_english ? "true" : "false")
       << ",\"max_chunk_seconds\":" << (eng.max_chunk_samples / SAMPLE_RATE);
    return os.str();
}

// --- Self-test mode ---------------------------------------------------------

int run_self_test(const WorkerConfig &cfg) {
    LoadedEngine eng;
    std::string err;
    if (!load_engine(cfg, eng, err)) {
        std::printf("{\"ok\":false,\"error\":%s}\n", json_str(err).c_str());
        std::fflush(stdout);
        return 1;
    }

    std::vector<float> silence(2 * SAMPLE_RATE, 0.0f);
    struct transcribe_run_params rp = make_run_params(eng);
    auto t0 = std::chrono::steady_clock::now();
    transcribe_status st = transcribe_run(eng.session, silence.data(),
                                          static_cast<int>(silence.size()), &rp);
    auto t1 = std::chrono::steady_clock::now();
    double latency_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();

    if (st != TRANSCRIBE_OK) {
        std::string msg = std::string("Silence inference failed: ") + transcribe_status_string(st);
        std::printf("{\"ok\":false,\"error\":%s}\n", json_str(msg).c_str());
        std::fflush(stdout);
        return 1;
    }

    const char *raw_text = transcribe_full_text(eng.session);
    std::string cleaned = strip_nospeech(raw_text);
    if (!cleaned.empty()) {
        std::string msg = "Silent audio produced non-empty text: " + cleaned;
        std::printf("{\"ok\":false,\"error\":%s,\"raw_silence\":%s}\n",
                    json_str(msg).c_str(), json_str(raw_text ? raw_text : "").c_str());
        std::fflush(stdout);
        return 1;
    }

    struct transcribe_timings timings;
    transcribe_timings_init(&timings);
    transcribe_get_timings(eng.session, &timings);

    std::ostringstream os;
    os.setf(std::ios::fixed);
    os.precision(1);
    os << "{\"ok\":true," << build_device_fields(eng)
       << ",\"load_ms\":" << timings.load_ms
       << ",\"latency_ms\":" << latency_ms
       << ",\"raw_silence\":" << json_str(raw_text ? raw_text : "")
       << "}\n";
    std::fputs(os.str().c_str(), stdout);
    std::fflush(stdout);
    return 0;
}

// --- Resident socket worker mode --------------------------------------------

int run_worker(const WorkerConfig &cfg) {
    // Kernel parent-death protection with getppid() race check.
    const pid_t ppid_before = ::getppid();
    ::prctl(PR_SET_PDEATHSIG, SIGKILL);
    if (cfg.expected_ppid > 0) {
        if (::getppid() != cfg.expected_ppid) {
            ::_exit(0);
        }
    } else if (::getppid() != ppid_before || ::getppid() == 1) {
        ::_exit(0);
    }

    // Immediate exit on parent socket hangup even during native compute/load.
    std::atomic<bool> shutting_down{false};
    std::thread watchdog([fd = cfg.sock_fd, &shutting_down]() {
        struct pollfd pfd{};
        pfd.fd = fd;
        pfd.events = POLLRDHUP;
        while (!shutting_down.load(std::memory_order_relaxed)) {
            int rc = ::poll(&pfd, 1, 250);
            if (rc > 0 && (pfd.revents & (POLLHUP | POLLRDHUP | POLLERR | POLLNVAL))) {
                if (!shutting_down.load(std::memory_order_relaxed)) {
                    ::_exit(0);
                }
                break;
            }
        }
    });

    LoadedEngine eng;
    std::string err;
    if (!load_engine(cfg, eng, err) || !warmup_gpu(eng, err)) {
        send_json_line(cfg.sock_fd,
                       "{\"ok\":false,\"event\":\"ready\",\"hardware\":" +
                           json_str(cfg.backend) + ",\"error\":" + json_str(err) + "}");
        shutting_down.store(true);
        watchdog.join();
        ::close(cfg.sock_fd);
        return 2;
    }

    if (!send_json_line(cfg.sock_fd,
                        "{\"ok\":true,\"event\":\"ready\"," + build_device_fields(eng) + "}")) {
        shutting_down.store(true);
        watchdog.join();
        ::close(cfg.sock_fd);
        return 0;
    }

    StreamReader reader{cfg.sock_fd, {}, -1};
    std::string line;
    int audio_fd = -1;
    std::vector<int16_t> raw_chunk;
    std::vector<float> f32_chunk;

    while (reader.read_line(line, audio_fd)) {
        struct FdGuard {
            int fd;
            ~FdGuard() {
                if (fd >= 0) ::close(fd);
            }
        } fd_guard{audio_fd};

        if (line.empty()) continue;

        JsonObject req;
        if (!parse_json_object(line, req)) {
            send_json_line(cfg.sock_fd, "{\"ok\":false,\"error\":\"Malformed JSON request\"}");
            continue;
        }

        const std::string op = get_str(req, "op", "recognize");
        const std::string req_id = get_str(req, "request_id", "");

        if (op == "shutdown") {
            shutting_down.store(true);
            send_json_line(cfg.sock_fd,
                           "{\"ok\":true,\"request_id\":" + json_str(req_id) +
                               ",\"event\":\"stopping\"}");
            break;
        }

        if (op != "recognize") {
            send_json_line(cfg.sock_fd,
                           "{\"ok\":false,\"request_id\":" + json_str(req_id) +
                               ",\"error\":" + json_str("Unknown op: " + op) + "}");
            continue;
        }

        if (audio_fd < 0) {
            send_json_line(cfg.sock_fd,
                           "{\"ok\":false,\"request_id\":" + json_str(req_id) +
                               ",\"error\":\"Missing audio spool fd\"}");
            continue;
        }

        const int64_t samples_i64 = get_i64(req, "samples", 0);
        const std::string encoding = get_str(req, "encoding", "s16le");
        struct stat st{};
        if (encoding != "s16le" || samples_i64 <= 0 || ::fstat(audio_fd, &st) != 0 ||
            !S_ISREG(st.st_mode) ||
            static_cast<uint64_t>(st.st_size) !=
                static_cast<uint64_t>(samples_i64) * BYTES_PER_SAMPLE) {
            send_json_line(cfg.sock_fd,
                           "{\"ok\":false,\"request_id\":" + json_str(req_id) +
                               ",\"error\":\"Invalid audio spool size or encoding\"}");
            continue;
        }

        const size_t total_samples = static_cast<size_t>(samples_i64);
        const auto t0 = std::chrono::steady_clock::now();
        struct transcribe_run_params rp = make_run_params(eng);
        std::vector<std::string> parts;
        size_t offset = 0;
        bool failed = false;
        bool backend_error = false;
        std::string run_err;

        while (offset < total_samples) {
            const size_t remaining = total_samples - offset;
            const size_t to_read = std::min(eng.max_chunk_samples, remaining);
            raw_chunk.resize(to_read);

            if (!pread_exact(audio_fd, raw_chunk.data(), to_read * BYTES_PER_SAMPLE,
                             static_cast<off_t>(offset * BYTES_PER_SAMPLE))) {
                failed = true;
                run_err = "Audio spool ended before declared sample count";
                break;
            }

            const size_t cut =
                (offset + to_read < total_samples) ? find_chunk_boundary(raw_chunk.data(), to_read) : to_read;
            f32_chunk.resize(cut);
            for (size_t i = 0; i < cut; ++i) {
                f32_chunk[i] = static_cast<float>(raw_chunk[i]) / 32768.0f;
            }

            transcribe_status status =
                transcribe_run(eng.session, f32_chunk.data(), static_cast<int>(cut), &rp);
            if (status == TRANSCRIBE_ERR_INPUT_TOO_SHORT) {
                offset += cut;
            } else if (status != TRANSCRIBE_OK) {
                failed = true;
                backend_error = (status == TRANSCRIBE_ERR_BACKEND || status == TRANSCRIBE_ERR_OOM);
                run_err = std::string("transcribe_run failed: ") + transcribe_status_string(status);
                break;
            } else {
                std::string piece = strip_nospeech(transcribe_full_text(eng.session));
                if (!piece.empty()) {
                    parts.push_back(std::move(piece));
                }
                offset += cut;
            }

            if (offset < total_samples) {
                double frac = std::min(0.99, static_cast<double>(offset) / static_cast<double>(total_samples));
                std::ostringstream prog;
                prog.setf(std::ios::fixed);
                prog.precision(4);
                prog << "{\"event\":\"progress\",\"request_id\":" << json_str(req_id)
                     << ",\"fraction\":" << frac << "}";
                send_json_line(cfg.sock_fd, prog.str());
            }
        }

        if (failed) {
            std::ostringstream errmsg;
            errmsg << "{\"ok\":false,\"request_id\":" << json_str(req_id)
                   << ",\"error\":" << json_str(run_err)
                   << ",\"backend_error\":" << (backend_error ? "true" : "false") << "}";
            send_json_line(cfg.sock_fd, errmsg.str());
            continue;
        }

        std::string joined;
        for (size_t i = 0; i < parts.size(); ++i) {
            if (i > 0) joined.push_back(' ');
            joined += parts[i];
        }

        const auto t1 = std::chrono::steady_clock::now();
        const double latency_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
        std::ostringstream reply;
        reply.setf(std::ios::fixed);
        reply.precision(1);
        reply << "{\"ok\":true,\"request_id\":" << json_str(req_id)
              << ",\"text\":" << json_str(joined)
              << ",\"latency_ms\":" << latency_ms << "}";
        send_json_line(cfg.sock_fd, reply.str());
    }

    shutting_down.store(true);
    watchdog.join();
    ::close(cfg.sock_fd);
    return 0;
}

bool load_config_file(const std::string &path, WorkerConfig &cfg,
                      bool has_model, bool has_backend, bool has_gpu_device, bool has_max_chunk) {
    std::ifstream in(path);
    if (!in) return false;
    std::ostringstream ss;
    ss << in.rdbuf();
    JsonObject obj;
    if (!parse_json_object(ss.str(), obj)) return false;
    if (!has_model) {
        std::string m = get_str(obj, "model_path");
        if (!m.empty()) cfg.model_path = m;
    }
    if (!has_backend) {
        std::string b = get_str(obj, "backend");
        if (b == "auto" || b == "gpu" || b == "cpu") cfg.backend = b;
    }
    if (!has_gpu_device) {
        auto it = obj.find("gpu_device");
        if (it != obj.end()) {
            if (it->second.kind == JsonVal::String) {
                cfg.gpu_device = is_auto_token(it->second.str) ? "" : it->second.str;
            } else if (it->second.kind == JsonVal::Number) {
                cfg.gpu_device = std::to_string(static_cast<int64_t>(it->second.num));
            }
        }
    }
    if (!has_max_chunk) {
        int64_t cs = get_i64(obj, "max_chunk_seconds", 0);
        if (cs >= 5) cfg.max_chunk_seconds = static_cast<int>(cs);
    }
    return true;
}

}  // namespace

int main(int argc, char **argv) {
    ::signal(SIGPIPE, SIG_IGN);
    transcribe_log_set(log_callback, nullptr);

    WorkerConfig cfg;
    std::string config_path;
    bool has_model = false;
    bool has_backend = false;
    bool has_gpu_device = false;
    bool has_max_chunk = false;

    for (int i = 1; i < argc; ++i) {
        std::string_view arg(argv[i]);
        auto next_val = [&](const char *name) -> std::string {
            if (i + 1 >= argc) {
                std::fprintf(stderr, "dusky_worker: missing value for %s\n", name);
                std::exit(2);
            }
            return argv[++i];
        };

        if (arg == "--config") {
            config_path = next_val("--config");
        } else if (arg == "--model") {
            cfg.model_path = next_val("--model");
            has_model = true;
        } else if (arg == "--backend") {
            cfg.backend = next_val("--backend");
            has_backend = true;
        } else if (arg == "--gpu-device") {
            cfg.gpu_device = next_val("--gpu-device");
            has_gpu_device = true;
        } else if (arg == "--module-dir") {
            cfg.module_dir = next_val("--module-dir");
        } else if (arg == "--max-chunk-seconds") {
            cfg.max_chunk_seconds = std::atoi(next_val("--max-chunk-seconds").c_str());
            has_max_chunk = true;
        } else if (arg == "--threads") {
            cfg.threads = std::atoi(next_val("--threads").c_str());
        } else if (arg == "--fd") {
            cfg.sock_fd = std::atoi(next_val("--fd").c_str());
        } else if (arg == "--ppid") {
            cfg.expected_ppid = static_cast<pid_t>(std::atol(next_val("--ppid").c_str()));
        } else if (arg == "--self-test") {
            cfg.self_test = true;
        } else {
            std::fprintf(stderr, "dusky_worker: unknown option: %s\n", argv[i]);
            return 2;
        }
    }

    if (!config_path.empty() &&
        !load_config_file(config_path, cfg, has_model, has_backend, has_gpu_device, has_max_chunk)) {
        std::fprintf(stderr, "dusky_worker: failed to read config: %s\n", config_path.c_str());
        return 2;
    }

    if (cfg.backend != "auto" && cfg.backend != "gpu" && cfg.backend != "cpu") {
        std::fprintf(stderr, "dusky_worker: --backend must be auto, gpu, or cpu\n");
        return 2;
    }

    if (cfg.model_path.empty()) {
        std::fprintf(stderr, "dusky_worker: --model (or model_path in --config) is required\n");
        return 2;
    }

    if (cfg.self_test) {
        return run_self_test(cfg);
    }

    if (cfg.sock_fd < 0) {
        std::fprintf(stderr, "dusky_worker: --fd is required outside --self-test\n");
        return 2;
    }

    return run_worker(cfg);
}
