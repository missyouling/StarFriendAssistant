import { Sky, Dimens } from '../common/Theme';
import { TunnelPhase } from '../model/Models';

/** 连接状态卡片：指示灯 + 主标题 + 三要素副标题。文案互斥，不残留过程话术。 */
@Component
export struct StatusCard {
  @Prop healthy: boolean;
  @Prop paired: boolean;
  @Prop phase: TunnelPhase;
  @Prop serverOnline: boolean;
  @State private breath: number = 1;

  private accent(): string {
    if (this.healthy) {
      return Sky.aurora;
    }
    if (this.phase === TunnelPhase.FAILED) {
      return Sky.alert;
    }
    if (this.phase === TunnelPhase.STARTING) {
      return Sky.comet;
    }
    return Sky.star;
  }

  private headline(): string {
    if (this.healthy) {
      return '连接正常';
    }
    if (!this.paired) {
      return '未绑定设备';
    }
    if (this.phase === TunnelPhase.STARTING) {
      return '正在连接';
    }
    if (this.phase === TunnelPhase.FAILED) {
      return '连接失败';
    }
    if (this.phase === TunnelPhase.RUNNING) {
      return '等待服务端确认';
    }
    return '隧道未启动';
  }

  private caption(): string {
    const bound: string = this.paired ? '已绑定' : '未绑定';
    let local: string = '未启动';
    if (this.phase === TunnelPhase.RUNNING) {
      local = '运行中';
    } else if (this.phase === TunnelPhase.STARTING) {
      local = '启动中';
    } else if (this.phase === TunnelPhase.FAILED) {
      local = '失败';
    }
    const server: string = this.serverOnline ? '在线' : '离线';
    return bound + '　·　本地 ' + local + '　·　服务端 ' + server;
  }

  build() {
    Column({ space: 10 }) {
      Row({ space: 10 }) {
        Circle()
          .width(10)
          .height(10)
          .fill(this.accent())
          .opacity(this.healthy ? 1 : this.breath)
        Text(this.headline())
          .fontSize(17)
          .fontWeight(FontWeight.Medium)
          .fontColor(Sky.text)
      }
      .width('100%')

      Text(this.caption())
        .fontSize(13)
        .fontColor(Sky.textDim)
        .width('100%')
    }
    .width('100%')
    .padding(Dimens.card)
    .borderRadius(Dimens.radius)
    .linearGradient({
      angle: 90,
      colors: [[StatusCard.withAlpha(this.accent(), 0.20), 0.0], [Sky.surface, 1.0]],
    })
    .onAppear(() => {
      // 呼吸效果只在非健康态跑，避免在线时无谓刷新
      if (!this.healthy) {
        animateTo({ duration: 1600, iterations: -1, curve: Curve.EaseInOut,
          playMode: PlayMode.Alternate }, () => {
          this.breath = 0.45;
        });
      }
    })
  }

  private static withAlpha(hex: string, alpha: number): string {
    // #RRGGBB + alpha → #AARRGGBB（ArkUI 用 ARGB）
    const a: number = Math.round(alpha * 255);
    const prefix: string = a.toString(16).padStart(2, '0');
    return '#' + prefix + hex.substring(1);
  }
}
