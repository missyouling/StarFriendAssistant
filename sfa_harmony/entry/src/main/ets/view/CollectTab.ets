import { Color2, Type, Radius, Space } from '../common/Theme';
import { AppIcon } from './Icons';

/**
 * 采集页（P2 占位）：承接后续「好友采集」功能配置。
 *
 * 设计依据（appllama-app-design-skill）：
 *  - 无顶部大标题，与连接/种植页统一清爽顶栏
 *  - 空状态说清「这里将放什么、何时可用」，不摆假开关
 *  - 状态用 surface + hairline，不抢主视觉
 */
@Component
export struct CollectTab {
  build() {
    Column() {
      Row() {
        Blank()
        Text('采集')
          .fontSize(Type.caption)
          .fontColor(Color2.labelTertiary)
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x3 })

      Scroll() {
        Column({ space: Space.x3 }) {
          // 空状态卡片
          Column({ space: Space.x3 }) {
            Row() {
              Text('好友采集')
                .fontSize(Type.title)
                .fontWeight(FontWeight.Medium)
                .fontColor(Color2.label)
                .layoutWeight(1)
              Text('P2 启用')
                .fontSize(Type.micro)
                .fontColor(Color2.labelTertiary)
                .padding({ left: 8, right: 8, top: 3, bottom: 3 })
                .borderRadius(Radius.badge)
                .backgroundColor(Color2.raised)
            }
            .width('100%')

            Divider().color(Color2.separator)

            Column({ space: Space.x2 }) {
              AppIcon({ kind: 'collect', iconSize: 34, color: Color2.labelTertiary })
              Text('好友采集配置将在这里提供')
                .fontSize(Type.body)
                .fontColor(Color2.label)
              Text('届时可配置采集间隔、刷新速度与采集范围；当前版本暂未开放。')
                .fontSize(Type.caption)
                .fontColor(Color2.labelSecondary)
                .lineHeight(20)
                .textAlign(TextAlign.Center)
            }
            .width('100%')
            .padding({ top: Space.x4, bottom: Space.x4 })
            .alignItems(HorizontalAlign.Center)
          }
          .width('100%')
          .padding(Space.x4)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })

          Text('自动种植与花园订单在「种植」页配置；运行日志在「日志」页查看。')
            .fontSize(Type.micro)
            .fontColor(Color2.labelTertiary)
            .width('100%')
            .lineHeight(18)

          Blank().height(Space.x4)
        }
        .width('100%')
        .padding({ bottom: Space.x4 })
      }
      .layoutWeight(1)
      .width('100%')
      .scrollBar(BarState.Off)
      .align(Alignment.Top)
    }
    .width('100%')
    .height('100%')
    .padding({ left: Space.x4, right: Space.x4 })
    .alignItems(HorizontalAlign.Start)
  }
}
