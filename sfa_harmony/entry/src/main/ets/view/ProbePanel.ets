import { Sky, Dimens } from '../common/Theme';
import { ProbeResult } from '../model/Models';

/** 本机探测 + 隧道诊断折叠面板。失败时自动展开，省掉手动点。 */
@Component
export struct ProbePanel {
  @Prop results: ProbeResult[];
  @Prop verdict: string;
  @Prop dialSummary: string;
  @Prop diagText: string;
  @Prop probing: boolean;
  @State private diagOpen: boolean = false;
  // ArkTS：组件回调必须作为构造参数，不能链式调用
  onTest: () => void = () => {};
  onRefreshDiag: () => void = () => {};

  private renderResult(item: ProbeResult): string {
    return item.reachable
      ? item.target + ' 可达 (' + item.elapsedMs + 'ms)'
      : item.target + ' 不可达：' + item.detail;
  }

  build() {
    Column({ space: 8 }) {
      Row() {
        Text('本机调试端口探测')
          .fontSize(14)
          .fontColor(Sky.text)
          .layoutWeight(1)
        Text(this.probing ? '探测中…' : '测试')
          .fontSize(13)
          .fontColor(Sky.comet)
          .onClick(() => {
            this.onTest();
          })
      }
      .width('100%')

      if (this.results.length === 0) {
        Text('点「测试」直连 127.0.0.1 与宿主机 IP，判断能否访问鸿蒙 hdc。')
          .fontSize(12)
          .fontColor(Sky.textDim)
          .width('100%')
      } else {
        ForEach(this.results, (item: ProbeResult) => {
          Text(this.renderResult(item))
            .fontSize(12)
            .fontFamily('monospace')
            .fontColor(item.reachable ? Sky.aurora : Sky.alert)
            .width('100%')
        }, (item: ProbeResult) => item.target)

        if (this.verdict.length > 0) {
          Text(this.verdict)
            .fontSize(12)
            .fontColor(Sky.comet)
            .width('100%')
        }
        if (this.dialSummary.length > 0) {
          Text('frpc 拨号记录：')
            .fontSize(12)
            .fontColor(Sky.textDim)
            .width('100%')
          Text(this.dialSummary)
            .fontSize(11)
            .fontFamily('monospace')
            .fontColor(Sky.alert)
            .width('100%')
        }
      }

      Divider().color(Sky.outline)
      Text(this.diagOpen ? '隧道诊断日志（点收起）' : '隧道诊断日志（点展开）')
        .fontSize(12)
        .fontColor(Sky.nebula)
        .onClick(() => {
          this.diagOpen = !this.diagOpen;
          if (this.diagOpen) {
            this.onRefreshDiag();
          }
        })

      if (this.diagOpen) {
        Text(this.diagText.length > 0 ? this.diagText : '暂无日志（隧道尚未启动过）')
          .fontSize(11)
          .fontFamily('monospace')
          .fontColor(Sky.textDim)
          .width('100%')
      }
    }
    .width('100%')
    .padding(Dimens.radiusSm)
    .borderRadius(Dimens.radiusSm)
    .backgroundColor(Sky.surface)
    .onAppear(() => {
      // 探测失败自动展开诊断
      const failed: boolean = this.results.some((item: ProbeResult) => !item.reachable);
      if (failed && !this.diagOpen) {
        this.diagOpen = true;
        this.onRefreshDiag();
      }
    })
  }

}
