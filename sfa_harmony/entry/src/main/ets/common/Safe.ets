/**
 * 反序列化防御工具（Gate 7C）。
 *
 * 背景：ArkTS 的 `JSON.parse(text) as TunnelParams` 只是类型断言，运行时不会补默认值。
 * 老版本 App 本地 AssetStore 里存的 tunnel JSON 没有 Gate 7B 新增的 `tunnel_token` /
 * `metadatas` 字段，直接访问 `params.metadatas.token.length` 会抛
 * `Cannot read property length of undefined`，导致升级后启动隧道直接失败。
 *
 * 所有外部 JSON（本地持久化 / 服务端响应）都必须先经这里归一化再使用。
 */

/** 任意值 → string：undefined/null/非字符串统一返回 ''（绝不返回 undefined）。 */
export function asString(value: Object | undefined | null): string {
  if (value === undefined || value === null) {
    return '';
  }
  if (typeof value === 'string') {
    return value as string;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  return '';
}

/** 任意值 → number：NaN/非数字返回兜底值。 */
export function asNumber(value: Object | undefined | null, fallback: number): number {
  if (value === undefined || value === null) {
    return fallback;
  }
  if (typeof value === 'number') {
    const n: number = value as number;
    return Number.isNaN(n) ? fallback : n;
  }
  if (typeof value === 'string') {
    const parsed: number = Number.parseFloat(value as string);
    return Number.isNaN(parsed) ? fallback : parsed;
  }
  return fallback;
}

/** 任意值 → boolean：字符串 'true'/'1' 也算真，其余按 Boolean 转换。 */
export function asBool(value: Object | undefined | null): boolean {
  if (value === undefined || value === null) {
    return false;
  }
  if (typeof value === 'boolean') {
    return value as boolean;
  }
  if (typeof value === 'string') {
    const low: string = (value as string).toLowerCase();
    return low === 'true' || low === '1' || low === 'yes' || low === 'on';
  }
  if (typeof value === 'number') {
    return (value as number) !== 0;
  }
  return Boolean(value);
}

/** 任意值 → 数组：非数组返回空数组，绝不返回 undefined。 */
export function asArray<T>(value: T[] | undefined | null): T[] {
  if (value === undefined || value === null || !Array.isArray(value)) {
    return [];
  }
  return value as T[];
}

/** 字符串长度（对 undefined/null 安全）。 */
export function lenOf(value: string | undefined | null): number {
  return typeof value === 'string' ? (value as string).length : 0;
}

/** 非空判断（对 undefined/null/空串都安全）。 */
export function hasText(value: string | undefined | null): boolean {
  return typeof value === 'string' && (value as string).length > 0;
}
