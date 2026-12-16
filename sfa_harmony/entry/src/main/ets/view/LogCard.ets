import { Sky, Dimens } from '../common/Theme';
import { LogLine } from '../model/Models';

/** 单卡片日志容器：等宽字体、条数统计、暂停滚动与清屏。 */
@Component
export struct LogCard {
  @Prop lines: LogLine[];
  @Prop autoScroll: boolean;
  private scroller: Scroller = new Scroller();
  onToggleScroll: () => void = () => {};
  onClear: () => void = () => {};

  build() {
    Column({ space: 8 }) {
      Row() {
        Text(this.lines.length + ' 条 · 上限 500')
          .fontSize(12)
          .fontColor(Sky.textDim)
          .layoutWeight(1)
        Row({ space: 6 }) {
          Button(this.autoScroll ? '暂停滚动' : '恢复滚动')
            .fontSize(12)
            .height(30)
            .backgroundColor(Color.Transparent)
            .fontColor(Sky.star)
            .borderWidth(1)
            .borderColor(Sky.outline)
            .borderRadius(10)
            .onClick(() => {
              this.onToggleScroll();
            })
          Button('清屏')
            .fontSize(12)
            .height(30)
            .backgroundColor(Color.Transparent)
            .fontColor(Sky.star)
            .borderWidth(1)
            .borderColor(Sky.outline)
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
              Text(LogCard.time(item.ts))
                .fontSize(11)
                .fontFamily('monospace')
                .fontColor(Sky.textDim)
              Text(item.text)
                .fontSize(11)
                .fontFamily('monospace')
                .fontColor(LogCard.levelColor(item.level))
                .layoutWeight(1)
            }
            .width('100%')
            .padding({ top: 2, bottom: 2 })
          }
        }, (item: LogLine, index: number) => String(item.ts) + '_' + index)
      }
      .width('100%')
      .layoutWeight(1)
      .scrollBar(BarState.Off)
      .onAppear(() => {
        this.scrollToBottom();
      })
    }
    .width('100%')
    .height('100%')
    .padding(Dimens.radiusSm)
    .borderRadius(Dimens.radius)
    .backgroundColor(Sky.surface)
  }

  private scrollToBottom(): void {
    if (this.autoScroll && this.lines.length > 0) {
      this.scroller.scrollEdge(Edge.Bottom);
    }
  }

  private static time(ts: number): string {
    const d: Date = new Date(ts * 1000);
    const pad = (n: number): string => n.toString().padStart(2, '0');
    return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }

  private static levelColor(level: string): string {
    const upper: string = level.toUpperCase();
    if (upper.includes('ERROR') || upper.includes('FAIL')) {
      return Sky.alert;
    }
    if (upper.includes('WARN')) {
      return Sky.comet;
    }
    return Sky.text;
  }

}
