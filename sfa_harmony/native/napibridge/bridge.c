// 鸿蒙 N-API 桥接层（纯 C）。
//
// 为什么不用 C++：C++ 会把 libc++_shared.so 写进 NEEDED，而鸿蒙系统镜像里
// 不保证有这个库，漏打进 HAP 就是"装上就闪退"。N-API 本身就是 C 接口，
// 用纯 C 实现后动态依赖只剩 libc.so 与系统自带的 libace_napi.z.so。
#include <stdlib.h>
#include <string.h>

#include "node_api.h"

// Go c-archive 导出的 C ABI（见 native/frpcabi/main.go）
extern char *sfa_start(const char *config_json);
extern char *sfa_stop(void);
extern char *sfa_status(void);
extern char *sfa_recent_log(const char *cache_dir, long lines);
extern char *sfa_diagnose(const char *host, long port);
extern void sfa_free(char *ptr);

static napi_value make_string(napi_env env, const char *text) {
  napi_value out = NULL;
  napi_create_string_utf8(env, text == NULL ? "" : text, NAPI_AUTO_LENGTH, &out);
  return out;
}

// 取出 Go 返回的堆字符串后立刻释放，避免每次调用泄漏
static napi_value take(napi_env env, char *raw) {
  napi_value out = make_string(env, raw);
  if (raw != NULL) {
    sfa_free(raw);
  }
  return out;
}

// 读取 JS 字符串到调用方缓冲区；返回实际长度
static size_t read_string(napi_env env, napi_value value, char *buffer, size_t capacity) {
  size_t len = 0;
  if (napi_get_value_string_utf8(env, value, buffer, capacity, &len) != napi_ok) {
    buffer[0] = '\0';
    return 0;
  }
  return len;
}

static napi_value js_start(napi_env env, napi_callback_info info) {
  size_t argc = 1;
  napi_value args[1];
  napi_get_cb_info(env, info, &argc, args, NULL, NULL);
  if (argc < 1) {
    return make_string(env, "{\"ok\":false,\"error\":\"缺少配置\"}");
  }
  char config[8192];
  read_string(env, args[0], config, sizeof(config));
  return take(env, sfa_start(config));
}

static napi_value js_stop(napi_env env, napi_callback_info info) {
  (void)info;
  return take(env, sfa_stop());
}

static napi_value js_status(napi_env env, napi_callback_info info) {
  (void)info;
  return take(env, sfa_status());
}

static napi_value js_recent_log(napi_env env, napi_callback_info info) {
  size_t argc = 2;
  napi_value args[2];
  napi_get_cb_info(env, info, &argc, args, NULL, NULL);
  if (argc < 2) {
    return make_string(env, "");
  }
  char dir[1024];
  read_string(env, args[0], dir, sizeof(dir));
  int64_t lines = 0;
  napi_get_value_int64(env, args[1], &lines);
  return take(env, sfa_recent_log(dir, (long)lines));
}

static napi_value js_diagnose(napi_env env, napi_callback_info info) {
  size_t argc = 2;
  napi_value args[2];
  napi_get_cb_info(env, info, &argc, args, NULL, NULL);
  if (argc < 2) {
    return make_string(env, "{}");
  }
  char host[256];
  read_string(env, args[0], host, sizeof(host));
  int64_t port = 0;
  napi_get_value_int64(env, args[1], &port);
  return take(env, sfa_diagnose(host, (long)port));
}

static napi_value init(napi_env env, napi_value exports) {
  napi_property_descriptor desc[] = {
      {"start", NULL, js_start, NULL, NULL, NULL, napi_default, NULL},
      {"stop", NULL, js_stop, NULL, NULL, NULL, napi_default, NULL},
      {"status", NULL, js_status, NULL, NULL, NULL, napi_default, NULL},
      {"recentLog", NULL, js_recent_log, NULL, NULL, NULL, napi_default, NULL},
      {"diagnose", NULL, js_diagnose, NULL, NULL, NULL, napi_default, NULL},
  };
  napi_define_properties(env, exports, sizeof(desc) / sizeof(desc[0]), desc);
  return exports;
}

// 模块名必须与文件名严格对应：libfrpcbridge.so → 注册名 "frpcbridge"。
// OHOS 会去掉 "lib" 前缀与 ".so" 后缀再查注册表，名字不符时
// ArkTS 侧 import 拿到 undefined，调用即抛 TypeError（表现为"点了没反应"）。
NAPI_MODULE(frpcbridge, init)
