/**
 * 深空星海配色。与安卓定稿版一致：
 * 正文 #E8ECF8 对底 #070B18 约 15:1，次要文字约 6.2:1，均高于 WCAG 4.5:1。
 */
export class Sky {
  static readonly void: string = '#070B18';
  static readonly deep: string = '#0B1224';
  static readonly surface: string = '#111A31';
  static readonly surfaceAlt: string = '#16203C';
  static readonly outline: string = '#2A3859';
  static readonly star: string = '#6C8CFF';
  static readonly nebula: string = '#A78BFA';
  static readonly comet: string = '#22D3EE';
  static readonly aurora: string = '#34D399';
  static readonly alert: string = '#FF7B72';
  static readonly text: string = '#E8ECF8';
  static readonly textDim: string = '#93A1BF';
}

export class Dimens {
  static readonly page: number = 20;
  static readonly card: number = 16;
  static readonly radius: number = 16;
  static readonly radiusSm: number = 12;
  static readonly gap: number = 14;
}
