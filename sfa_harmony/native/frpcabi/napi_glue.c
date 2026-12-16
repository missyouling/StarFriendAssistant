// N-API 方法实现：与 Go 导出的 sfa_* C ABI 对接。
// 单独成 .c 文件，由 cgo 的 CFLAGS 一起编译进同一个 .so。
#include <stdlib.h>

#include "node_api.h"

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

static napi_value take(napi_env env, char *raw) {
  napi_value out = make_string(env, raw);
  if (raw != NULL) {
    sfa_free(raw);
  }
  return out;
}

static size_t read_string(napi_env env, napi_value value, char *buffer, size_t capacity) {
  size_t len = 0;
  if (napi_get_value_string_utf8(env, value, buffer, capacity, &len) != napi_ok) {
    buffer[0] = '\0';
    return 0;
  }
  return len;
}

napi_value SfaStart(napi_env env, napi_callback_info info) {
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

napi_value SfaStop(napi_env env, napi_callback_info info) {
  (void)info;
  return take(env, sfa_stop());
}

napi_value SfaStatus(napi_env env, napi_callback_info info) {
  (void)info;
  return take(env, sfa_status());
}

napi_value SfaRecentLog(napi_env env, napi_callback_info info) {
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

napi_value SfaDiagnose(napi_env env, napi_callback_info info) {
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

napi_value SfaInit(napi_env env, napi_value exports) {
  napi_property_descriptor desc[] = {
      {"start", NULL, SfaStart, NULL, NULL, NULL, napi_default, NULL},
      {"stop", NULL, SfaStop, NULL, NULL, NULL, napi_default, NULL},
      {"status", NULL, SfaStatus, NULL, NULL, NULL, napi_default, NULL},
      {"recentLog", NULL, SfaRecentLog, NULL, NULL, NULL, napi_default, NULL},
      {"diagnose", NULL, SfaDiagnose, NULL, NULL, NULL, napi_default, NULL},
  };
  napi_define_properties(env, exports, sizeof(desc) / sizeof(desc[0]), desc);
  return exports;
}
