/**
 * 设计 Token（依据 appllama-app-design-skill 的 native fidelity laws）。
 *
 * 三条铁律：
 *  1. 只有一个强调色 accent；其余由中性色承载。
 *  2. 只有一个灰阶家族（冷灰），不混暖灰。
 *  3. 圆角与间距写成规则，不得随手混用。
 */
export class Color2 {
  /** 底层画布：全屏渐变的两端都取自这一族，避免发灰。 */
  static readonly canvas: string = '#070B18';
  static readonly canvasDeep: string = '#0A1020';
  /** 一级卡片表面。 */
  static readonly surface: string = '#101828';
  /** 抬升表面：输入框、次级按钮。 */
  static readonly raised: string = '#18233A';
  /** 1px 内高光描边。 */
  static readonly hairline: string = '#1AFFFFFF';
  /** 分割线。 */
  static readonly separator: string = '#14FFFFFF';

  /** 主文字。 */
  static readonly label: string = '#F2F5FC';
  /** 次文字。 */
  static readonly labelSecondary: string = '#8E9BB5';
  /** 三级文字：仅用于极弱提示。 */
  static readonly labelTertiary: string = '#5C6880';

  /** 唯一强调色。 */
  static readonly accent: string = '#5B8DEF';
  /** 强调色按下态。 */
  static readonly accentPressed: string = '#4A78D6';
  /** 强调色淡背景（选中胶囊）。 */
  static readonly accentSoft: string = '#265B8DEF';

  /** 状态语义。 */
  static readonly ok: string = '#3DD68C';
  static readonly warn: string = '#F5A524';
  static readonly danger: string = '#F2555A';

  /** 兼容旧引用：全部映射到新 Token，避免遗漏。 */
  static readonly void: string = '#070B18';
  static readonly deep: string = '#0A1020';
  static readonly surfaceAlt: string = '#18233A';
  static readonly outline: string = '#1AFFFFFF';
  static readonly star: string = '#5B8DEF';
  static readonly nebula: string = '#8E9BB5';
  static readonly comet: string = '#5B8DEF';
  static readonly aurora: string = '#3DD68C';
  static readonly alert: string = '#F2555A';
  static readonly text: string = '#F2F5FC';
  static readonly textDim: string = '#8E9BB5';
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
  static readonly void: string = Color2.canvas;
  static readonly deep: string = Color2.canvasDeep;
  static readonly surface: string = Color2.surface;
  static readonly surfaceAlt: string = Color2.raised;
  static readonly outline: string = Color2.hairline;
  static readonly star: string = Color2.accent;
  static readonly nebula: string = Color2.labelSecondary;
  static readonly comet: string = Color2.accent;
  static readonly aurora: string = Color2.ok;
  static readonly alert: string = Color2.danger;
  static readonly text: string = Color2.label;
  static readonly textDim: string = Color2.labelSecondary;
}

export class Dimens {
  static readonly page: number = 16;
  static readonly card: number = 16;
  static readonly radius: number = 16;
  static readonly radiusSm: number = 10;
  static readonly gap: number = 12;
}
