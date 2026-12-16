// 极简占位：真正的 N-API 符号由预编译的 libfrpcbridge.so 提供，
// 这里只声明模块入口，保证 CMake 能产出一个可被 ArkTS import 的 so。
#include "napi/native_api.h"

static napi_value Init(napi_env env, napi_value exports) {
  return exports;
}

static napi_module demoModule = {
    .nm_version = 1,
    .nm_flags = 0,
    .nm_filename = nullptr,
    .nm_register_func = Init,
    .nm_modname = "sfa_frpc",
    .nm_priv = nullptr,
    .reserved = {0},
};

extern "C" __attribute__((constructor)) void RegisterModule(void) {
  napi_module_register(&demoModule);
}
