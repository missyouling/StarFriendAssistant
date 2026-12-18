import { Color2, Type, Radius, Space, ThemeStore } from '../common/Theme';
import { AppIcon } from './Icons';

/**
 * 设置页：分组列表（调试地址与端口 / 后台与自动重连 / 外观主题）。
 *
 * Gate 8A 清理：
 *  - 彻底删除「调试探测 / 隧道日志」与「设备解绑」两个分组（含确认弹层），
 *    同时消除文本溢出遮挡；
 *  - 返回按钮改为整行可点（44 高命中区 + 图标 + 「返回」），并在 Index 的
 *    onBackPress 里接管系统返回键，确保左上角返回一定回到连接页；
 *  - 新增「外观主题」分组：星穹温室（暗色默认）/ 鸿蒙晴昼（浅色）双主题切换。
 */
@Component
export struct SettingsPage {
  @Link hostIp: string;
  @Link port: string;
  @Link keepAlive: boolean;
  @Link keepAliveMode: string;
  @Link autoReconnect: boolean;
  @State private theme: string = 'orbital';

  onBack: () => void = () => {};
  onThemeChange: (name: string) => void = () => {};

  aboutToAppear(): void {
    this.theme = ThemeStore.currentName();
  }

  private pickTheme(name: string): void {
    if (this.theme === name) {
      return;
    }
    this.theme = name;
    this.onThemeChange(name);
  }

  build() {
    Column() {
      // 顶栏：返回（整行可点）+ 标题
      Row({ space: Space.x2 }) {
        Row({ space: Space.x1 }) {
          AppIcon({ kind: 'back', iconSize: 19, color: Color2.label })
          Text('返回')
            .fontSize(Type.caption)
            .fontColor(Color2.label)
        }
        .height(44)
        .padding({ left: Space.x2, right: Space.x2 })
        .borderRadius(Radius.field)
        .backgroundColor(Color2.raised)
        .onClick(() => { this.onBack(); })

        Text('设置')
          .fontSize(Type.title)
          .fontWeight(FontWeight.Bold)
          .fontColor(Color2.label)
          .layoutWeight(1)
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x4 })

      Scroll() {
        Column({ space: Space.x6 }) {
          // 分组 1：调试地址与端口
          Column({ space: Space.x2 }) {
            this.GroupLabel('调试地址与端口')
            Column({ space: Space.x3 }) {
              TextInput({ text: this.hostIp, placeholder: '留空走 127.0.0.1' })
                .type(InputType.Normal)
                .fontSize(Type.body)
                .fontColor(Color2.label)
                .placeholderColor(Color2.labelTertiary)
                .backgroundColor(Color2.raised)
                .borderRadius(Radius.field)
                .height(44)
                .width('100%')
                .onChange((value: string) => {
                  this.hostIp = value.slice(0, 64);
                })

              TextInput({ text: this.port, placeholder: '42555' })
                .type(InputType.Number)
                .fontSize(Type.body)
                .fontColor(Color2.label)
                .placeholderColor(Color2.labelTertiary)
                .backgroundColor(Color2.raised)
                .borderRadius(Radius.field)
                .height(44)
                .width('100%')
                .onChange((value: string) => {
                  this.port = value.replace(/[^0-9]/g, '').slice(0, 5);
                })

              Text('鸿蒙「无线调试」显示的是宿主机地址，端口默认 42555。修改后返回自动重启隧道。')
                .fontSize(Type.micro)
                .fontColor(Color2.labelTertiary)
                .width('100%')
            }
            .width('100%')
            .padding(Space.x4)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })
          }
          .width('100%')

          // 分组 2：后台与自动重连
          Column({ space: Space.x2 }) {
            this.GroupLabel('后台与自动重连')
            Column() {
              this.ToggleRow('后台保活', '息屏保持隧道在线',
                this.keepAlive, (value: boolean) => {
                  this.keepAlive = value;
                })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              Column({ space: Space.x3 }) {
                Column({ space: 2 }) {
                  Text('后台保活方式')
                    .fontSize(Type.body).fontColor(Color2.label)
                  Text('音频保活稳定；定位保活不打断视频播放，且不上报坐标')
                    .fontSize(Type.micro).fontColor(Color2.labelTertiary)
                }
                .width('100%')
                .alignItems(HorizontalAlign.Start)
                Row({ space: Space.x2 }) {
                  Text('音频保活')
                    .fontSize(Type.caption)
                    .fontColor(this.keepAliveMode === 'audio' ? Color2.accent : Color2.labelSecondary)
                    .fontWeight(this.keepAliveMode === 'audio' ? FontWeight.Medium : FontWeight.Normal)
                    .textAlign(TextAlign.Center)
                    .layoutWeight(1)
                    .height(40)
                    .borderRadius(Radius.field)
                    .backgroundColor(this.keepAliveMode === 'audio' ? Color2.accentSoft : Color2.raised)
                    .onClick(() => { this.keepAliveMode = 'audio'; })
                  Text('定位保活（不打断视频）')
                    .fontSize(Type.caption)
                    .fontColor(this.keepAliveMode === 'location' ? Color2.accent : Color2.labelSecondary)
                    .fontWeight(this.keepAliveMode === 'location' ? FontWeight.Medium : FontWeight.Normal)
                    .textAlign(TextAlign.Center)
                    .layoutWeight(1)
                    .height(40)
                    .borderRadius(Radius.field)
                    .backgroundColor(this.keepAliveMode === 'location' ? Color2.accentSoft : Color2.raised)
                    .onClick(() => { this.keepAliveMode = 'location'; })
                }
                .width('100%')
              }
              .width('100%')
              .padding({ left: Space.x4, right: Space.x4, top: Space.x3, bottom: Space.x3 })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              this.ToggleRow('自动重连隧道', '断网或切换网络后自动恢复',
                this.autoReconnect, (value: boolean) => {
                  this.autoReconnect = value;
                })
            }
            .width('100%')
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })
          }
          .width('100%')

          // 分组 3：外观主题（与 Web 端双主题一致）
          Column({ space: Space.x2 }) {
            this.GroupLabel('外观主题')
            Row({ space: Space.x2 }) {
              Text('星穹温室')
                .fontSize(Type.body)
                .fontColor(this.theme === 'orbital' ? Color2.accent : Color2.labelSecondary)
                .fontWeight(this.theme === 'orbital' ? FontWeight.Medium : FontWeight.Normal)
                .textAlign(TextAlign.Center)
                .layoutWeight(1)
                .height(40)
                .borderRadius(Radius.field)
                .backgroundColor(this.theme === 'orbital' ? Color2.accentSoft : Color2.raised)
                .onClick(() => { this.pickTheme('orbital'); })

              Text('鸿蒙晴昼')
                .fontSize(Type.body)
                .fontColor(this.theme === 'daylight' ? Color2.accent : Color2.labelSecondary)
                .fontWeight(this.theme === 'daylight' ? FontWeight.Medium : FontWeight.Normal)
                .textAlign(TextAlign.Center)
                .layoutWeight(1)
                .height(40)
                .borderRadius(Radius.field)
                .backgroundColor(this.theme === 'daylight' ? Color2.accentSoft : Color2.raised)
                .onClick(() => { this.pickTheme('daylight'); })
            }
            .width('100%')
            .padding(Space.x3)
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })
          }
          .width('100%')

          Blank().height(Space.x6)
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
    .backgroundColor(Color2.canvas)
  }

  @Builder
  GroupLabel(title: string) {
    Text(title)
      .fontSize(Type.micro)
      .fontColor(Color2.labelTertiary)
      .width('100%')
      .padding({ left: Space.x1 })
  }

  @Builder
  ToggleRow(label: string, hint: string, checked: boolean, onChange: (value: boolean) => void) {
    Row({ space: Space.x3 }) {
      Column({ space: 2 }) {
        Text(label).fontSize(Type.body).fontColor(Color2.label)
        Text(hint).fontSize(Type.micro).fontColor(Color2.labelTertiary)
      }
      .layoutWeight(1)
      .alignItems(HorizontalAlign.Start)

      Toggle({ type: ToggleType.Switch, isOn: checked })
        .selectedColor(Color2.accent)
        .onChange((value: boolean) => { onChange(value); })
    }
    .width('100%')
    .padding({ left: Space.x4, right: Space.x4, top: Space.x3, bottom: Space.x3 })
  }
}
