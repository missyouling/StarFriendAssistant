import { Color2, Type, Radius, Space, ThemeStore } from '../common/Theme';
import { AppIcon } from './Icons';

/**
 * 设置页（Gate 8E 精修 + Gate 10D 解除绑定）：
 *  - 去掉顶部大标题「设置」，减少无效留白；
 *  - 左上角改为 42×42 柔和浅底圆角图标返回按钮（纯 fill ic_back.svg，热区 >= 40×40vp）；
 *  - 卡片顺序：调试地址与端口 → 后台保活（音频长任务保活 / 定位长任务保活 / 自动重连隧道）→ 外观主题；
 *  - Gate 10D：底部「解除绑定」带二次确认弹窗（仅已绑定时显示），确认后由上层调用服务端解绑、
 *    停隧道与保活、置 desired_tunnel_on=false、清除本地凭据并恢复扫码图标；
 *  - 文案精简干练：副标题去口水话，只保留必要提示。
 */
@Component
export struct SettingsPage {
  @Link hostIp: string;
  @Link port: string;
  @Link keepAliveAudio: boolean;
  @Link keepAliveLocation: boolean;
  @Link autoReconnect: boolean;
  @Prop bound: boolean;
  @State private theme: string = 'orbital';

  onBack: () => void = () => {};
  onThemeChange: (name: string) => void = () => {};
  onKeepAliveChange: (audio: boolean, location: boolean) => void = () => {};
  onUnbind: () => void = () => {};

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

  /** Gate 10D：解除绑定二次确认弹窗（不可撤销，确认后恢复未绑定态）。 */
  private confirmUnbind(): void {
    AlertDialog.show({
      title: '解除绑定',
      message: '解除后本机将立即离线并清除绑定凭证，需要重新扫码才能再次接入。确认解除吗？',
      autoCancel: true,
      alignment: DialogAlignment.Center,
      primaryButton: {
        value: '取消',
        fontColor: Color2.labelSecondary,
        action: () => {},
      },
      secondaryButton: {
        value: '确认解除',
        fontColor: Color2.danger,
        action: () => {
          this.onUnbind();
        },
      },
    });
  }

  build() {
    Column() {
      // 顶栏：仅保留轻量图标返回按钮（无大标题）
      Row() {
        Row() {
          AppIcon({ kind: 'back', iconSize: 20, color: Color2.label })
        }
        .width(42)
        .height(42)
        .justifyContent(FlexAlign.Center)
        .alignItems(VerticalAlign.Center)
        .borderRadius(Radius.field)
        .backgroundColor(Color2.raised)
        .border({ width: 1, color: Color2.hairline })
        .accessibilityText('返回上一页')
        .onClick(() => { this.onBack(); })
      }
      .width('100%')
      .padding({ top: Space.x2, bottom: Space.x3 })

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

              Text('鸿蒙「无线调试」显示的是宿主机地址，端口默认 42555，修改后返回自动重启隧道。')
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

          // 分组 2：后台保活（音频 / 定位独立开关）与自动重连
          Column({ space: Space.x2 }) {
            this.GroupLabel('后台保活与自动重连')
            Column() {
              this.ToggleRow('音频长任务保活', 'AVSession + 8kHz 底噪流，息屏不掉线',
                this.keepAliveAudio, (value: boolean) => {
                  this.keepAliveAudio = value;
                  this.onKeepAliveChange(value, this.keepAliveLocation);
                })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              this.ToggleRow('定位长任务保活', '不打断视频；仅维持长任务，不读取坐标',
                this.keepAliveLocation, (value: boolean) => {
                  this.keepAliveLocation = value;
                  this.onKeepAliveChange(this.keepAliveAudio, value);
                })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              this.ToggleRow('自动重连隧道', '断网或切网后自动恢复',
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

          // 分组 4：Gate 10D 解除绑定（仅已绑定时显示，二次确认）
          if (this.bound) {
            Column({ space: Space.x2 }) {
              this.GroupLabel('设备绑定')
              Column({ space: Space.x2 }) {
                Text('解除绑定')
                  .fontSize(Type.body)
                  .fontWeight(FontWeight.Medium)
                  .fontColor(Color2.danger)
                  .textAlign(TextAlign.Center)
                  .width('100%')
                  .height(46)
                  .borderRadius(Radius.field)
                  .backgroundColor(Color2.dangerSoft)
                  .border({ width: 1, color: Color2.hairline })
                  .onClick(() => { this.confirmUnbind(); })
                Text('解除后立即离线并清除本机凭证，需重新扫码接入。')
                  .fontSize(Type.micro)
                  .fontColor(Color2.labelTertiary)
                  .width('100%')
                  .textAlign(TextAlign.Center)
              }
              .width('100%')
              .padding(Space.x4)
              .borderRadius(Radius.card)
              .backgroundColor(Color2.surface)
              .border({ width: 1, color: Color2.hairline })
            }
            .width('100%')
          }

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
