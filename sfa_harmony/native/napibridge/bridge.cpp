// 鸿蒙 N-API 桥接层：把 libfrpcbridge.a 的 C 符号包成 ArkTS 可调用的 JS 模块。
//
// 设计取舍：所有方法都返回 string（JSON），入参也全是 string/number，
// 避免 napi 复杂类型在不同 API 版本间的行为差异。
#include <node_api.h>

#include <cstdlib>
#include <string>

extern "C" {
char *sfa_start(const char *config_json);
char *sfa_stop(void);
char *sfa_status(void);
char *sfa_recent_log(const char *cache_dir, long lines);
char *sfa_diagnose(const char *host, long port);
void sfa_free(char *ptr);
}

namespace {

napi_value MakeString(napi_env env, const char *text) {
  napi_value out = nullptr;
  napi_create_string_utf8(env, text == nullptr ? "" : text, NAPI_AUTO_LENGTH, &out);
  return out;
}

// 取出 Go 返回的 C 字符串后立刻释放，避免每次调用泄漏
napi_value Take(napi_env env, char *raw) {
  napi_value out = MakeString(env, raw);
  if (raw != nullptr) sfa_free(raw);
  return out;
}

std::string ReadString(napi_env env, napi_value value) {
  size_t len = 0;
  napi_get_value_string_utf8(env, value, nullptr, 0, &len);
  std::string buffer(len, '\0');
  napi_get_value_string_utf8(env, value, buffer.data(), len + 1, &len);
  return buffer;
}

napi_value Start(napi_env env, napi_callback_info info) {
  size_t argc = 1;
  napi_value args[1];
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  if (argc < 1) return MakeString(env, "{\"ok\":false,\"error\":\"缺少配置\"}");
  std::string config = ReadString(env, args[0]);
  return Take(env, sfa_start(config.c_str()));
}

napi_value Stop(napi_env env, napi_callback_info) {
  return Take(env, sfa_stop());
}

napi_value Status(napi_env env, napi_callback_info) {
  return Take(env, sfa_status());
}

napi_value RecentLog(napi_env env, napi_callback_info info) {
  size_t argc = 2;
  napi_value args[2];
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  if (argc < 2) return MakeString(env, "");
  std::string dir = ReadString(env, args[0]);
  int64_t lines = 0;
  napi_get_value_int64(env, args[1], &lines);
  return Take(env, sfa_recent_log(dir.c_str(), static_cast<long>(lines)));
}

napi_value Diagnose(napi_env env, napi_callback_info info) {
  size_t argc = 2;
  napi_value args[2];
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  if (argc < 2) return MakeString(env, "{}");
  std::string host = ReadString(env, args[0]);
  int64_t port = 0;
  napi_get_value_int64(env, args[1], &port);
  return Take(env, sfa_diagnose(host.c_str(), static_cast<long>(port)));
}

napi_value Init(napi_env env, napi_value exports) {
  napi_property_descriptor desc[] = {
      {"start", nullptr, Start, nullptr, nullptr, nullptr, napi_default, nullptr},
      {"stop", nullptr, Stop, nullptr, nullptr, nullptr, napi_default, nullptr},
      {"status", nullptr, Status, nullptr, nullptr, nullptr, napi_default, nullptr},
      {"recentLog", nullptr, RecentLog, nullptr, nullptr, nullptr, napi_default, nullptr},
      {"diagnose", nullptr, Diagnose, nullptr, nullptr, nullptr, napi_default, nullptr},
  };
  napi_define_properties(env, exports, sizeof(desc) / sizeof(desc[0]), desc);
  return exports;
}

}  // namespace

NAPI_MODULE(sfa_frpc, Init)
