import { Sky } from '../common/Theme';

/**
 * 矢量图标集：全部用 Canvas 手绘。
 *
 * 为什么不用 SymbolGlyph：系统符号名（$r('sys.symbol.ohos_xxx')）在不同
 * SDK 版本间不一致，写错会直接编译失败（Unknown resource name）。
 * 手绘图标零资源依赖，观感可控，且绝不会因符号缺失变空白。
 */
@Component
export struct AppIcon {
  @Prop kind: string = 'connect';
  @Prop iconSize: number = 22;
  @Prop color: string = Sky.text;
  @Prop active: boolean = false;

  build() {
    Canvas(this.ctx())
      .width(this.iconSize)
      .height(this.iconSize)
      .onReady(() => {
        this.paint();
      })
  }

  private ctx(): CanvasRenderingContext2D {
    return new CanvasRenderingContext2D(new RenderingContextSettings(true));
  }

  private paint(): void {
    const c: CanvasRenderingContext2D = this.ctx();
    const s: number = this.iconSize;
    const w: number = Math.max(1.5, s * 0.09);
    c.strokeStyle = this.color;
    c.fillStyle = this.color;
    c.lineWidth = w;
    c.lineCap = 'round';
    c.lineJoin = 'round';

    if (this.kind === 'connect') {
      // 环形链节：两个相交圆环
      c.beginPath();
      c.arc(s * 0.36, s * 0.5, s * 0.24, 0, Math.PI * 2);
      c.stroke();
      c.beginPath();
      c.arc(s * 0.64, s * 0.5, s * 0.24, 0, Math.PI * 2);
      c.stroke();
      return;
    }
    if (this.kind === 'control') {
      // 播放三角
      c.beginPath();
      c.moveTo(s * 0.36, s * 0.28);
      c.lineTo(s * 0.74, s * 0.5);
      c.lineTo(s * 0.36, s * 0.72);
      c.closePath();
      c.fill();
      return;
    }
    if (this.kind === 'logs') {
      // 三横线
      for (let i = 0; i < 3; i++) {
        const y: number = s * (0.32 + i * 0.18);
        c.beginPath();
        c.moveTo(s * 0.26, y);
        c.lineTo(s * 0.74, y);
        c.stroke();
      }
      return;
    }
    if (this.kind === 'scan') {
      // 四角取景框 + 中线
      const arm: number = s * 0.26;
      const p: number = w / 2;
      const corners: number[][] = [
        [p, p, 1, 1], [s - p, p, -1, 1],
        [p, s - p, 1, -1], [s - p, s - p, -1, -1],
      ];
      for (const item of corners) {
        c.beginPath();
        c.moveTo(item[0] + item[2] * arm, item[1]);
        c.lineTo(item[0], item[1]);
        c.lineTo(item[0], item[1] + item[3] * arm);
        c.stroke();
      }
      c.beginPath();
      c.moveTo(s * 0.3, s * 0.5);
      c.lineTo(s * 0.7, s * 0.5);
      c.stroke();
      return;
    }
    if (this.kind === 'settings') {
      // 齿轮：外圆 + 8 齿
      const cx: number = s / 2;
      const cy: number = s / 2;
      c.beginPath();
      c.arc(cx, cy, s * 0.22, 0, Math.PI * 2);
      c.stroke();
      for (let i = 0; i < 8; i++) {
        const angle: number = (Math.PI * 2 / 8) * i;
        c.beginPath();
        c.moveTo(cx + Math.cos(angle) * s * 0.28, cy + Math.sin(angle) * s * 0.28);
        c.lineTo(cx + Math.cos(angle) * s * 0.4, cy + Math.sin(angle) * s * 0.4);
        c.stroke();
      }
      return;
    }
    if (this.kind === 'back') {
      // 左箭头
      c.beginPath();
      c.moveTo(s * 0.6, s * 0.28);
      c.lineTo(s * 0.36, s * 0.5);
      c.lineTo(s * 0.6, s * 0.72);
      c.stroke();
      return;
    }
    // 兜底：圆环
    c.beginPath();
    c.arc(s / 2, s / 2, s * 0.3, 0, Math.PI * 2);
    c.stroke();
  }
}
