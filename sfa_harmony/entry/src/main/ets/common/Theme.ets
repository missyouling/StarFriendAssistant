/**
 * 设计 Token（依据 appllama-app-design-skill 的 native fidelity laws）。
 *
 * 三条铁律：
 *  1. 只有一个强调色 accent；其余由中性色承载。
 *  2. 只有一个灰阶家族（冷灰），不混暖灰。
 *  3. 圆角与间距写成规则，不得随手混用。
 *
 * Gate 8A：新增双主题（与 Web 端一致）
 *  - orbital  星穹温室（暗色，默认）
 *  - daylight 鸿蒙晴昼（浅色）
 * 两套配色落在同一组语义 token 上，Color2 / Sky 改为 getter 按当前主题取值；
 * 页面只需在顶层（Index）切换并重建，即可全局生效。
 */

export type ThemeName = 'orbital' | 'daylight';
/** Gate 12B：主题偏好三态（与 Web 端 100% 一致）：daylight / orbital / auto。 */
export type ThemePref = 'orbital' | 'daylight' | 'auto';

/** 自动日夜时段：06:00~18:59 浅色（daylight），19:00~05:59 深色（orbital）。 */
export const AUTO_DAY_START_HOUR: number = 6;
export const AUTO_DAY_END_HOUR: number = 19;

/**
 * 全局主题状态（单例，由 Index 负责持久化与驱动刷新）。
 *
 * Gate 12B：升级为三态循环 —— 鸿蒙晴昼（daylight）→ 星穹温室（orbital）→ 自动切换（auto），
 * 与 Web 端 user_settings.theme 字段双向同步。auto 模式下按本地小时换算实际生效主题，
 * 由 Index 定时（每 60 秒）检测跨分界点自动切换。
 */
export class ThemeStore {
  /** 当前实际生效主题（palette 选择依据）。 */
  private static current: ThemeName = 'orbital';
  /** 用户偏好原值（含 auto）。 */
  private static pref: ThemePref = 'orbital';

  /** 当前实际生效主题名。注意不能叫 name()：会与 Function.name 内置属性冲突导致 ArkTS 编译失败。 */
  static currentName(): ThemeName {
    return ThemeStore.current;
  }

  /** 用户偏好原值：orbital / daylight / auto。 */
  static prefName(): ThemePref {
    return ThemeStore.pref;
  }

  /** 按本地小时换算 auto 模式的实际主题（与 Web auto_theme_for_hour 同口径）。 */
  static autoThemeForHour(hour: number): ThemeName {
    let h: number = Math.floor(hour) % 24;
    if (h < 0) {
      h += 24;
    }
    return (h >= AUTO_DAY_START_HOUR && h < AUTO_DAY_END_HOUR) ? 'daylight' : 'orbital';
  }

  /** 写入偏好并换算实际主题；返回实际生效主题。 */
  static set(name: string): ThemeName {
    const pref: ThemePref = name === 'daylight' ? 'daylight' : (name === 'auto' ? 'auto' : 'orbital');
    ThemeStore.pref = pref;
    if (pref === 'auto') {
      ThemeStore.current = ThemeStore.autoThemeForHour(new Date().getHours());
    } else {
      ThemeStore.current = pref;
    }
    return ThemeStore.current;
  }

  /** Gate 12B：自动模式下按当前小时重新换算（跨分界点时返回 true 表示主题发生变化）。 */
  static refreshAuto(): boolean {
    if (ThemeStore.pref !== 'auto') {
      return false;
    }
    const next: ThemeName = ThemeStore.autoThemeForHour(new Date().getHours());
    if (next === ThemeStore.current) {
      return false;
    }
    ThemeStore.current = next;
    return true;
  }

  static isLight(): boolean {
    return ThemeStore.current === 'daylight';
  }
}

/** 语义调色板：两套主题的同名 token。 */
class Palette {
  canvas: string = '';
  canvasDeep: string = '';
  surface: string = '';
  raised: string = '';
  hairline: string = '';
  separator: string = '';
  label: string = '';
  labelSecondary: string = '';
  labelTertiary: string = '';
  accent: string = '';
  accentPressed: string = '';
  accentSoft: string = '';
  ok: string = '';
  warn: string = '';
  danger: string = '';
  scrim: string = '';
  bar: string = '';
  dangerSoft: string = '';
  okSoft: string = '';
  gridLine: string = '';
  accentFill: string = '';
  /** Gate 15B：底部导航未选中态次级灰（Apple 系统灰）/ 毛玻璃顶部分隔线。 */
  tabIdle: string = '';
  barLine: string = '';
  /** Gate 16B：底栏严格跟随 App 主题的半透明底色（暗夜 #F5141416 / 晴昼 #F5FFFFFF）。 */
  tabBarBg: string = '';
}

/**
 * Gate 13D：双色调色板升级为 Web 端 Gate 14F 的 Apple 设计语言权威 Token
 *  浅色 daylight：画布 #F5F5F7 / 卡片 #FFFFFF / 墨色 #1D1D1F · #424245 · #6E6E73 / 品牌蓝 #0071E3
 *  深色 orbital ：画布 #0B0B0D / 卡片 #1D1D1F / 抬升 #2C2C2E / 主字 #F5F5F7 / 链接与次级强调 #2997FF
 * 语义徽章与 Web 同源：绿 #248A3D/#EAF7EE · 橙 #B25000/#FFF4E5 · 红 #D70015/#FFF0F0（深色 #30D158/#FF9F0A/#FF453A）
 * 所有圆角 / 间距 / 字号规则保持不变。
 */
const ORBITAL: Palette = {
  canvas: '#0B0B0D', canvasDeep: '#141416', surface: '#1D1D1F', raised: '#2C2C2E',
  hairline: '#1AFFFFFF', separator: '#14FFFFFF',
  label: '#F5F5F7', labelSecondary: '#D2D2D7', labelTertiary: '#98989D',
  accent: '#2997FF', accentPressed: '#0077ED', accentSoft: '#2939A7FF',
  ok: '#30D158', warn: '#FF9F0A', danger: '#FF453A',
  scrim: '#B3000000', bar: '#CC1D1D1F',
  dangerSoft: '#29FF453A', okSoft: '#2930D158', gridLine: '#1AFFFFFF',
  accentFill: '#0071E3',
  tabIdle: '#8E8E93', barLine: '#2C2C2E', tabBarBg: '#F5141416',
};

const DAYLIGHT: Palette = {
  canvas: '#F5F5F7', canvasDeep: '#F5F5F7', surface: '#FFFFFF', raised: '#F5F5F7',
  hairline: '#0F000000', separator: '#FFE8E8ED',
  label: '#1D1D1F', labelSecondary: '#424245', labelTertiary: '#6E6E73',
  accent: '#0071E3', accentPressed: '#0066CC', accentSoft: '#1A0071E3',
  ok: '#248A3D', warn: '#B25000', danger: '#D70015',
  scrim: '#99000000', bar: '#CCFFFFFF',
  dangerSoft: '#FFF0F0', okSoft: '#EAF7EE', gridLine: '#FFE5E5EA',
  accentFill: '#0071E3',
  tabIdle: '#6E6E73', barLine: '#E5E5EA', tabBarBg: '#F5FFFFFF',
};

export class Color2 {
  private static palette(): Palette {
    return ThemeStore.isLight() ? DAYLIGHT : ORBITAL;
  }

  /** 底层画布：全屏渐变的两端都取自这一族，避免发灰。 */
  static get canvas(): string { return Color2.palette().canvas; }
  static get canvasDeep(): string { return Color2.palette().canvasDeep; }
  /** 一级卡片表面。 */
  static get surface(): string { return Color2.palette().surface; }
  /** 抬升表面：输入框、次级按钮。 */
  static get raised(): string { return Color2.palette().raised; }
  /** 1px 内高光描边。 */
  static get hairline(): string { return Color2.palette().hairline; }
  /** 分割线。 */
  static get separator(): string { return Color2.palette().separator; }

  /** 主文字。 */
  static get label(): string { return Color2.palette().label; }
  /** 次文字。 */
  static get labelSecondary(): string { return Color2.palette().labelSecondary; }
  /** 三级文字：仅用于极弱提示。 */
  static get labelTertiary(): string { return Color2.palette().labelTertiary; }

  /** 唯一强调色。 */
  static get accent(): string { return Color2.palette().accent; }
  /** 强调色按下态。 */
  static get accentPressed(): string { return Color2.palette().accentPressed; }
  /** 强调色淡背景（选中胶囊）。 */
  static get accentSoft(): string { return Color2.palette().accentSoft; }

  /** 状态语义。 */
  static get ok(): string { return Color2.palette().ok; }
  static get warn(): string { return Color2.palette().warn; }
  static get danger(): string { return Color2.palette().danger; }
  /** 弹层遮罩。 */
  static get scrim(): string { return Color2.palette().scrim; }
  /** 底栏 / 悬浮条背景。 */
  static get bar(): string { return Color2.palette().bar; }
  /** 危险语义淡背景（红色错误条）。 */
  static get dangerSoft(): string { return Color2.palette().dangerSoft; }
  /** 成功语义淡背景（保活徽章）。 */
  static get okSoft(): string { return Color2.palette().okSoft; }
  /** 图表网格线。 */
  static get gridLine(): string { return Color2.palette().gridLine; }
  /** Gate 13D：Apple 蓝实心主按钮填充色（浅深双主题均为 #0071E3）。 */
  static get accentFill(): string { return Color2.palette().accentFill; }
  /** Gate 15B：底栏未选中态次级灰（暗夜 #8E8E93 / 晴昼 #6E6E73）。 */
  static get tabIdle(): string { return Color2.palette().tabIdle; }
  /** Gate 15B：毛玻璃底栏顶部分隔线（暗夜 #2C2C2E / 晴昼 #E5E5EA）。 */
  static get barLine(): string { return Color2.palette().barLine; }
  /** Gate 16B：底栏半透明底色（严格跟随 App 主题，不随系统浅色发灰）。 */
  static get tabBarBg(): string { return Color2.palette().tabBarBg; }

  /** 兼容旧引用：全部映射到新 Token，避免遗漏。 */
  static get void(): string { return Color2.palette().canvas; }
  static get deep(): string { return Color2.palette().canvasDeep; }
  static get surfaceAlt(): string { return Color2.palette().raised; }
  static get outline(): string { return Color2.palette().hairline; }
  static get star(): string { return Color2.palette().accent; }
  static get nebula(): string { return Color2.palette().labelSecondary; }
  static get comet(): string { return Color2.palette().accent; }
  static get aurora(): string { return Color2.palette().ok; }
  static get alert(): string { return Color2.palette().danger; }
  static get text(): string { return Color2.palette().label; }
  static get textDim(): string { return Color2.palette().labelSecondary; }
}

/** 字号层级：一屏只允许一个 display 尺寸。 */
export class Type {
  static readonly display: number = 28;
  static readonly title: number = 20;
  static readonly body: number = 15;
  static readonly caption: number = 13;
  static readonly micro: number = 11;
}

/** 圆角尺度：按钮胶囊、卡片 16、输入框 10、徽章 8。 */
export class Radius {
  static readonly pill: number = 26;
  static readonly card: number = 16;
  static readonly field: number = 10;
  static readonly badge: number = 8;
}

/** 间距基准 8：只允许这些值。 */
export class Space {
  static readonly x1: number = 4;
  static readonly x2: number = 8;
  static readonly x3: number = 12;
  static readonly x4: number = 16;
  static readonly x6: number = 24;
  static readonly x8: number = 32;
}

/** 动效时长：按压 120ms，状态过渡 220ms。 */
export class Motion {
  static readonly press: number = 120;
  static readonly state: number = 220;
}

export class Sky {
  static get void(): string { return Color2.canvas; }
  static get deep(): string { return Color2.canvasDeep; }
  static get surface(): string { return Color2.surface; }
  static get surfaceAlt(): string { return Color2.raised; }
  static get outline(): string { return Color2.hairline; }
  static get star(): string { return Color2.accent; }
  static get nebula(): string { return Color2.labelSecondary; }
  static get comet(): string { return Color2.accent; }
  static get aurora(): string { return Color2.ok; }
  static get alert(): string { return Color2.danger; }
  static get text(): string { return Color2.label; }
  static get textDim(): string { return Color2.labelSecondary; }
}

export class Dimens {
  static readonly page: number = 16;
  static readonly card: number = 16;
  static readonly radius: number = 16;
  static readonly radiusSm: number = 10;
  static readonly gap: number = 12;
}
