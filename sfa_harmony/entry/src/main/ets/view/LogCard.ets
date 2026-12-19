import { Color2, Type, Radius, Space } from '../common/Theme';
import { LogLine } from '../model/Models';
import { AppIcon } from './Icons';

/** 单卡片日志容器：等宽字体、条数统计、暂停滚动与清屏。 */
@Component
export struct LogCard {
  @Prop @Watch('onLinesChanged') lines: LogLine[];
  @Prop autoScroll: boolean;
  private scroller: Scroller = new Scroller();
  /** 列表是否已挂载：未挂载时调 scrollEdge 会抛异常（闪退源之一）。 */
  private mounted: boolean = false;
  onToggleScroll: () => void = () => {};
  onClear: () => void = () => {};
  /** Gate 10E：一键复制当前全部日志到系统剪贴板。 */
  onCopy: () => void = () => {};

  build() {
    Column({ space: 8 }) {
      Row() {
        Text(this.lines.length + ' 条 · 上限 500')
          .fontSize(Type.caption)
          .fontColor(Color2.labelSecondary)
          .layoutWeight(1)
        Row({ space: 6 }) {
          Button(this.autoScroll ? '暂停滚动' : '恢复滚动')
            .fontSize(Type.caption)
            .height(30)
            .backgroundColor(Color.Transparent)
            .fontColor(Color2.accent)
            .borderWidth(1)
            .borderColor(Color2.hairline)
            .borderRadius(10)
            .onClick(() => {
              this.onToggleScroll();
            })
          // Gate 10E：一键复制图标按钮（纯 fill SVG，无 stroke），位于暂停滚动 / 清屏旁
          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'copy', iconSize: 15, color: Color2.accent })
          }
          .width(30)
          .height(30)
          .backgroundColor(Color2.raised)
          .borderWidth(1)
          .borderColor(Color2.hairline)
          .accessibilityText('复制日志')
          .onClick(() => {
            this.onCopy();
          })
          Button('清屏')
            .fontSize(Type.caption)
            .height(30)
            .backgroundColor(Color.Transparent)
            .fontColor(Color2.accent)
            .borderWidth(1)
            .borderColor(Color2.hairline)
            .borderRadius(10)
            .onClick(() => {
              this.onClear();
            })
        }
      }
      .width('100%')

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
