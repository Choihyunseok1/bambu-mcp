// Windows x64, MSVC /MD. Bambu Studio v02.07.01.62 NetworkAgent interface.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include "bambu_networking.hpp"
#include "json.hpp"
#include <charconv>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <filesystem>
#include <iostream>
#include <mutex>
#include <windows.h>
using namespace BBL;
using namespace std;
using namespace std::chrono_literals;
using J = nlohmann::json;
namespace fs = std::filesystem;
HMODULE lib;
void *agent;
template <class R, class... A> R net(const char *name, A... args)
{
    auto fn =
        reinterpret_cast<R (*)(void *, A...)>(GetProcAddress(lib, ("bambu_network_" + string(name)).c_str()));
    if (!fn)
        throw runtime_error("Missing plugin operation: " + string(name));
    return fn(agent, move(args)...);
}
J select_fields(const J &src, initializer_list<const char *> names)
{
    J v = J::object();
    for (auto k : names)
        if (src.contains(k))
            v[k] = src.at(k);
    return v;
}

mutex data_m;
condition_variable updated;
J last_status = J::object();
string dev;
int received_count = 0;
void receive(string id, string message)
{
    try
    {
        lock_guard<mutex> l(data_m);
        if (id != dev)
            return;
        auto j = J::parse(message, nullptr, false);
        if (!j.contains("print"))
            return;
        auto &p = j.at("print");
        if (p.value("command", "") != "push_status")
            return;
        received_count++;
        if (p.value("msg", 1) == 0)
            last_status = p;
        else if (!last_status.empty())
            last_status.merge_patch(p);
        updated.notify_all();
    }
    catch (...)
    {
    }
}
J summary(const J &s)
{
    J v = select_fields(s, {"gcode_state",
                            "subtask_name",
                            "gcode_file",
                            "stg_cur",
                            "mc_percent",
                            "mc_remaining_time",
                            "layer_num",
                            "total_layer_num",
                            "mc_print_error_code",
                            "print_error",
                            "nozzle_diameter",
                            "nozzle_type",
                            "nozzle_temper",
                            "bed_temper",
                            "ams_status",
                            "tray_now",
                            "msg",
                            "mc_print_stage",
                            "sdcard",
                            "home_flag"});
    // Match voska/bambu v0.3.0's decoded developer-mode field.
    if (s.contains("fun") && s["fun"].is_string())
    {
        const auto &flags = s.at("fun").get_ref<const string &>();
        uint64_t bits = 0;
        const char *end = flags.data() + flags.size();
        const auto parsed = from_chars(flags.data(), end, bits, 16);
        if (parsed.ec == errc{} && parsed.ptr == end)
            v["developer_mode"] = (bits & 0x20000000u) == 0;
    }
    if (s.contains("hms") && s["hms"].is_array())
    {
        v["hms"] = J::array();
        for (auto &x : s["hms"])
            v["hms"].push_back(select_fields(x, {"attr", "code"}));
    }
    if (s.contains("ams"))
    {
        v["ams"] = select_fields(s["ams"], {"ams_exist_bits", "tray_exist_bits", "tray_now", "tray_tar",
                                            "tray_reading_bits", "tray_is_bbl_bits", "version"});
        if (s["ams"].contains("ams"))
            for (auto &a : s["ams"]["ams"])
            {
                J u = select_fields(a, {"id", "humidity", "temp", "type"});
                if (a.contains("tray"))
                    for (auto &t : a["tray"])
                        u["trays"].push_back(select_fields(
                            t, {"id", "tray_type", "tray_sub_brands", "tray_info_idx", "tray_color", "remain",
                                "tray_weight", "cols", "ctype", "tray_state", "tray_name"}));
                v["ams"]["units"].push_back(u);
            }
    }
    if (s.contains("device"))
    {
        auto &d = s["device"];

        if (d.contains("extruder") && d["extruder"].contains("info"))
            for (auto &e : d["extruder"]["info"])
                v["extruder"].push_back(select_fields(
                    e, {"id", "nozzle_diameter", "diameter", "hnow", "hotend", "state", "temp", "nozzle_type"}));
    }
    return v;
}
int push_status()
{
    J query = {{"pushing",
                {{"sequence_id", to_string(GetTickCount64() % 1000000)},
                 {"command", "pushall"},
                 {"version", 1},
                 {"push_target", 1}}}};
    return net<int>("send_message", dev, query.dump(), 0, 0);
}

bool check_ready(const J &live, const J &req)
{
    auto state = live.value("gcode_state", "");
    if (state != "IDLE" && state != "FINISH")
        return false;
    if (live.at("print_error") != 0 || live.at("ams_status") != 0 || live.at("nozzle_diameter") != "0.4" ||
        live.value("mc_print_error_code", "0") != "0" || live.at("hms") != req.at("checked_hms"))
        return false;
    const auto &ams = live.at("ams");
    int tray = req.at("tray");
    if (tray < 0 || tray >= 16 || !(stoul(ams.at("tray_exist_bits").get<string>(), nullptr, 16) & (1u << tray)) ||
        stoul(ams.at("tray_reading_bits").get<string>(), nullptr, 16))
        return false;
    for (auto &u : ams.at("units"))
        if (u.at("id") == to_string(tray / 4))
            for (auto &t : u.at("trays"))
                if (t.at("id") == to_string(tray % 4))
                    return t.at("tray_type") == "PLA" && t.at("tray_info_idx") == req.at("material") &&
                           t.at("tray_color") == req.at("target");
    return false;
}
J submit(const J &req, J out)
{
    if (!req.value("plate_clear", false) || out.at("model") != req.at("model") ||
        dev.substr(0, 3) != req.at("series"))
        throw runtime_error("Printer or confirmation changed");
    int tray = req.at("tray");
    PrintParams p{};
    p.dev_id = dev;
    p.dev_name = req.at("printer").get<string>();
    p.plate_index = 1;
    p.project_name = req.at("title").get<string>();
    p.preset_name = p.project_name + "_plate_1";
    p.filename = fs::u8path(req.at("path").get<string>()).string();
    p.config_filename = fs::u8path(req.at("profile").get<string>()).string();
    p.connection_type = "cloud";
    p.print_type = "from_normal";
    p.comments = "no_ip";
    p.use_ssl_for_ftp = true;
    p.use_ssl_for_mqtt = true;
    p.ams_mapping = J::array({tray}).dump();
    p.ams_mapping2 = J::array({J{{"ams_id", tray / 4}, {"slot_id", tray % 4}}}).dump();
    p.ams_mapping_info = J::array({J{{"ams", tray},
                                     {"filamentType", "PLA"},
                                     {"filamentId", req.at("material")},
                                     {"nozzleId", 0},
                                     {"sourceColor", req.at("source")},
                                     {"targetColor", req.at("target")}}})
                             .dump();
    p.nozzles_info = "[]";
    p.task_use_ams = true;
    p.task_bed_type = "textured_plate";
    p.task_bed_leveling = true;
    p.auto_bed_leveling = 1;
    p.auto_flow_cali = 2;
    p.task_layer_inspect = true;
    p.try_emmc_print = req.at("model") == "P2S";
    auto matching = [&] {
        auto s = last_status.value("gcode_state", "");
        return (s == "RUNNING" || s == "PREPARE" || s == "SLICING" || s == "PAUSE") &&
               last_status.value("subtask_name", "").find(p.project_name) != string::npos;
    };
    OnWaitFn wait = [&](int, string) {
        unique_lock<mutex> lock(data_m);
        return updated.wait_for(lock, 20s, matching);
    };
    OnUpdateStatusFn update = [](int stage, int code, string) {
        // The text may include private URLs. Only expose numeric status values.
        cout << "MCP_PROGRESS " << stage << " " << code << endl;
    };
    {
        lock_guard<mutex> lock(data_m);
        if (!check_ready(summary(last_status), req))
            throw runtime_error("Printer/AMS changed before submission");
    }
    cout << "MCP_SUBMIT" << endl;
    out["send_result"] = net<int>("start_print", p, update, WasCancelledFn([] { return false; }), wait);
    {
        unique_lock<mutex> lock(data_m);
        if (out.at("send_result") != BAMBU_NETWORK_SIGNED_ERROR)
            updated.wait_for(lock, 18s, matching);
        out["matched"] = matching();
        out["live"] = summary(last_status);
    }
    return out;
}
J run(const J &req)
{
    fs::path cfg = fs::u8path(req.at("config").get<string>()), studio = fs::u8path(req.at("studio").get<string>());
    SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
    AddDllDirectory(studio.c_str());
    auto dll = cfg / L"plugins" / L"bambu_networking.dll";
    lib =
        LoadLibraryExW(dll.c_str(), nullptr, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
    if (!lib)
        throw runtime_error("Plugin loading failed " + to_string(GetLastError()));
    auto create = reinterpret_cast<void *(*)(string)>(GetProcAddress(lib, "bambu_network_create_agent"));
    auto version = reinterpret_cast<string (*)()>(GetProcAddress(lib, "bambu_network_get_version"));
    if (!create || !version)
        throw runtime_error("Incompatible network plugin");
    auto ver = version();
    if (ver != "02.07.01.51")
        throw runtime_error("Unsupported networking plugin version");
    agent = create(cfg.u8string());
    if (!agent)
        throw runtime_error("Network initialization failed");
    auto country = req.value("country", "Others");
    net<int>("set_config_dir", cfg.u8string());
    net<int>("set_cert_file", (studio / L"resources" / L"cert").u8string(), string("slicer_base64.cer"));
    net<int>("set_extra_http_header", map<string, string>{{"X-BBL-Client-Name", "bambu-local-mcp"},
                                                          {"X-BBL-Client-Version", "1.2.0"},
                                                          {"X-BBL-OS-Type", "windows"}});
    net<int>("set_get_country_code_fn", GetCountryCodeFn([country] { return country; }));
    net<int>("set_queue_on_main_fn", QueueOnMainFn([](function<void()> f) {
                 if (f)
                     f();
             }));
    net<int>("set_country_code", country);
    int status = net<int>("start");
    for (int i = 0; i < 20 && !net<bool>("is_user_login"); i++)
        Sleep(150);
    J out = {{"plugin", ver}, {"login", net<bool>("is_user_login")}, {"start", status}};
    if (!out.at("login").get<bool>())
        throw runtime_error("Sign into Bambu Studio first");
    string body;
    unsigned code = 0;
    int rc = net<int>("get_user_print_info", &code, &body);
    out["http"] = code;
    out["result"] = rc;
    auto devices = J::parse(body, nullptr, false);
    if (rc != 0 || code != 200 || !devices.contains("devices"))
        throw runtime_error("Bambu device list failed, HTTP " + to_string(code));
    out["printers"] = J::array();
    for (auto &d : devices["devices"])
    {
        out["printers"].push_back(
            select_fields(d, {"dev_name", "dev_product_name", "dev_model_name", "dev_online", "online",
                              "print_status", "dev_model", "dev_product", "name"}));
    }
    if (req.at("op") == "list")
        return out;
    int count = 0;
    for (auto &d : devices["devices"])
        if (d.value("dev_name", "") == req.at("printer"))
        {
            dev = d.at("dev_id");
            count++;
            out["series"] = dev.substr(0, 3);
            out["model"] = d.value("dev_product_name", "");
        }
    if (count != 1 || dev.empty())
        throw runtime_error("Printer name missing or ambiguous");
    net<int>("set_on_message_fn", OnMessageFn(receive));
    net<void>("enable_multi_machine", true);
    out["connect"] = net<int>("connect_server");
    for (int i = 0; i < 80 && !net<bool>("is_server_connected"); i++)
        Sleep(125);
    if (!net<bool>("is_server_connected"))
        throw runtime_error("Cloud connection timed out");
    out["subscribe"] = net<int>("start_subscribe", string("app"));
    out["add"] = net<int>("add_subscribe", vector<string>{dev});
    Sleep(850);
    for (int pass = 0; pass < 2; pass++)
    {
        out["query"] = push_status();
        unique_lock<mutex> lock(data_m);
        if (updated.wait_for(lock, 6s, [] { return last_status.contains("gcode_state"); }))
            break;
    }
    {
        lock_guard<mutex> lock(data_m);
        out["received_count"] = received_count;
        out["live"] = summary(last_status);
        // Only the explicit local pairing operation needs the serial and address.
        if (req.at("op") == "pair" && last_status.contains("net") && last_status["net"].contains("info"))
        {
            out["serial"] = dev;
            for (const auto &iface : last_status["net"]["info"])
            {
                if (iface.contains("ip") && iface["ip"].is_number_integer() && iface["ip"] != 0)
                    out["addresses"].push_back(iface["ip"].get<uint32_t>());
            }
        }
    }
    if (req.at("op") == "submit")
        return submit(req, out);
    return out;
}
int main()
{
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX);
    J output;
    try
    {
        J req;
        cin >> req;
        output = run(req);
    }
    catch (const runtime_error &e)
    {
        output = {{"error", e.what()}};
    }
    catch (...)
    {
        output = {{"error", "Network response format not supported"}};
    }
    cout << "MCP_RESULT " << output.dump(-1, ' ', false, J::error_handler_t::replace) << endl;
    if (agent)
        net<int>("destroy_agent");
    return 0;
}
