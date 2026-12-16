/**
 * libfrpcbridge.so 的类型声明。
 *
 * 文件名必须与 entry/libs/<abi>/ 下的 .so 同名，ArkTS 才能把它当作
 * "原生模块" 解析（否则 import 报找不到模块）。
 */
export const start: (configJson: string) => string;
export const stop: () => string;
export const status: () => string;
export const recentLog: (cacheDir: string, lines: number) => string;
export const diagnose: (host: string, port: number) => string;
