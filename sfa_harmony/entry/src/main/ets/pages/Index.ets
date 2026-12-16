import { Sky } from '../common/Theme';

@Entry
@Component
struct Index {
  @State tab: number = 0;

  build() {
    Column() {
      Text('星友助手')
        .fontSize(24)
        .fontWeight(FontWeight.Bold)
        .fontColor(Sky.text)
        .width('100%')
        .padding({ left: 20, top: 12, bottom: 8 })

      Text(['连接', '控制', '日志'][this.tab])
        .fontSize(20)
        .fontColor(Sky.textDim)
        .width('100%')
        .padding({ left: 20, bottom: 12 })

      Blank()

      Row() {
        this.TabItem(0, '连接')
        this.TabItem(1, '控制')
        this.TabItem(2, '日志')
      }
      .width('100%')
      .height(64)
      .justifyContent(FlexAlign.SpaceAround)
    }
    .width('100%')
    .height('100%')
    .backgroundColor(Sky.void)
  }

  @Builder
  TabItem(index: number, label: string) {
    Column() {
      Text(label)
        .fontSize(12)
        .fontColor(this.tab === index ? Sky.star : Sky.textDim)
    }
    .onClick(() => { this.tab = index; })
  }
}
