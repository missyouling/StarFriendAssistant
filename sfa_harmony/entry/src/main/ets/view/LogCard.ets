import { Color2, Type, Radius } from '../common/Theme';
import { LogLine } from '../model/Models';

/** 单卡片日志容器：等宽字体纯阅读区（Gate 10G：按钮行移至页面顶栏，空间全部留给日志）。 */
@Component
export struct LogCard {
  @Prop @Watch('onLinesChanged') lines: LogLine[];
  @Prop autoScroll: boolean;
  private scroller: Scroller = new Scroller();
  /** 列表是否已挂载：未挂载时调 scrollEdge 会抛异常（闪退源之一）。 */
  private mounted: boolean = false;

  build() {
    Column({ space: 8 }) {
      List({ scroller: this.scroller }) {
        ForEach(this.lines, (item: LogLine) => {
          ListItem() {
            Row({ space: 8 }) {
              Text(LogCard.stamp(item))
                .fontSize(Type.micro)
                .fontFamily('monospace')
                .fontColor(Color2.labelSecondary)
              Text(item.text)
                .fontSize(Type.micro)
                .fontFamily('monospace')
                .fontColor(LogCard.levelColor(item.level))
                .layoutWeight(1)
            }
            .width('100%')
            .padding({ top: 2, bottom: 2 })
          }
        }, (item: LogLine, index: number) => String(item.ts) + '_' + item.time + '_' + index)
      }
      .width('100%')
      .layoutWeight(1)
      .scrollBar(BarState.Off)
      // Gate 15B：滚动容器上下呼吸留白，避免首/末行紧贴卡片圆角产生裁切感
      .padding({ top: 10, bottom: 10 })
      .onAppear(() => {
        this.mounted = true;
        this.scrollToBottom();
      })
      .onDisAppear(() => {
        this.mounted = false;
      })
    }
    .width('100%')
    .height('100%')
    .padding(Radius.field)
    .borderRadius(Radius.card)
    .backgroundColor(Color2.surface)
  }

  private scrollToBottom(): void {
    if (!this.mounted || !this.autoScroll || this.lines.length === 0) {
      return;
    }
    try {
      this.scroller.scrollEdge(Edge.Bottom);
    } catch (error) {
      // 列表尚未完成布局时 scrollEdge 会抛，忽略即可
    }
  }

  /** lines 变化时贴底。@Watch 保证只在数据变更时触发，不在每帧重绘时调。 */
  private onLinesChanged(): void {
    if (this.mounted && this.autoScroll) {
      setTimeout(() => {
        this.scrollToBottom();
      }, 60);
    }
  }

  /** 优先使用后端返回的东八区 line.time；缺省时按 UTC+8 固定偏移兜底。 */
  private static stamp(item: LogLine): string {
    if (item.time.length > 0) {
      return item.time;
    }
    return LogCard.time(item.ts);
  }

  /** 东八区 HH:MM:SS：用固定 +8h 偏移，不依赖设备本地时区设置。 */
  private static time(ts: number): string {
    const d: Date = new Date((ts + 8 * 3600) * 1000);
    const pad = (n: number): string => n.toString().padStart(2, '0');
    return pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes()) + ':' + pad(d.getUTCSeconds());
  }

  private static levelColor(level: string): string {
    const upper: string = level.toUpperCase();
    if (upper.includes('ERROR') || upper.includes('FAIL')) {
      return Color2.danger;
    }
    if (upper.includes('WARN')) {
      return Color2.accent;
    }
    return Color2.label;
  }

}
