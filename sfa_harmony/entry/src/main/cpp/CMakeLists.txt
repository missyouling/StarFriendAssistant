cmake_minimum_required(VERSION 3.5.0)
project(sfa_frpc)

# 预编译好的静态库（CI 里由 Go c-archive 产出，放到 entry/libs/arm64-v8a/）
set(LIB_DIR ${CMAKE_CURRENT_SOURCE_DIR}/../../../libs/arm64-v8a)

add_library(frpcbridge SHARED IMPORTED)
set_target_properties(frpcbridge PROPERTIES IMPORTED_LOCATION ${LIB_DIR}/libfrpcbridge.so)

# 工程侧的 napi 声明（仅用于类型，实际符号来自上面的 .so）
add_library(sfa_frpc SHARED napi_init.cpp)
target_link_libraries(sfa_frpc PUBLIC frpcbridge)
