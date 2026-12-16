import { Sky, Dimens } from '../common/Theme';
import { Credential } from '../service/Credential';
import { ApiClient } from '../service/ApiClient';
import { TunnelBridge } from '../service/TunnelBridge';

/** 二级设置页：顶栏返回 + 侧滑返回，改动即时提示。 */
@Component
export struct SettingsPage {
  @Link hostIp: string;
  @Link port: string;
  @Link keepAlive: boolean;
  @Link autoReconnect: boolean;
  @State private toast: string = '';
  @State private confirmUnbind: boolean = false;
  onBack: () => void = () => {};
  onUnbind: () => void = () => {};

  build() {
    Stack() {
    Column({ space: Dimens.gap }) {
      Row({ space: 8 }) {
        Button('←')
          .fontSize(20).width(40).height(40).backgroundColor(Color.Transparent)
          .fontColor(Sky.comet).borderRadius(10)
          .onClick(() => { this.onBack(); })
        Text('设置')
          .fontSize(20).fontWeight(FontWeight.Bold).fontColor(Sky.text).layoutWeight(1)
      }
      .width('100%')

      if (this.toast.length > 0) {
        Text(this.toast).fontSize(12).fontColor(Sky.aurora).width('100%')
      }

      Text('宿主机调试地址').fontSize(13).fontColor(Sky.nebula).width('100%')
      TextInput({ text: this.hostIp, placeholder: '留空走 127.0.0.1' })
        .type(InputType.Normal)
        .fontColor(Sky.text)
        .placeholderColor(Sky.textDim)
        .backgroundColor(Sky.surface)
        .borderRadius(Dimens.radiusSm)
        .width('100%')
        .onChange((value: string) => {
          this.hostIp = value.slice(0, 64);
          this.toast = '调试地址已保存';
        })

      TextInput({ text: this.port, placeholder: '42555' })
        .type(InputType.Number)
        .fontColor(Sky.text)
        .placeholderColor(Sky.textDim)
        .backgroundColor(Sky.surface)
        .borderRadius(Dimens.radiusSm)
        .width('100%')
        .onChange((value: string) => {
          const digits: string = value.replace(/[^0-9]/g, '').slice(0, 5);
          this.port = digits;
          this.toast = '调试端口已保存';
        })

      Text('鸿蒙「无线调试」页显示的是宿主机地址；默认端口 42555。修改后返回会自动重启隧道。')
        .fontSize(12).fontColor(Sky.textDim).width('100%')

      Text('运行').fontSize(13).fontColor(Sky.nebula).width('100%')
      this.ToggleRow('后台音频保活', '静音前台服务，不占用音频焦点', this.keepAlive,
        (value: boolean) => { this.keepAlive = value; this.toast = value ? '已开启保活' : '已关闭保活'; })
      this.ToggleRow('自动重连隧道', '断网或切换 Wi-Fi/5G 后自动恢复', this.autoReconnect,
        (value: boolean) => { this.autoReconnect = value; this.toast = '设置已保存'; })

      Text('设备').fontSize(13).fontColor(Sky.nebula).width('100%')
      Button('解绑设备')
        .width('100%').height(44).fontSize(14).fontColor(Sky.alert)
        .backgroundColor(Color.Transparent).borderWidth(1).borderColor(Sky.outline).borderRadius(12)
        .onClick(() => { this.confirmUnbind = true; })
      Text('解绑会吊销服务端凭据并清除本机加密存储，需要重新扫码配对。')
        .fontSize(12).fontColor(Sky.textDim).width('100%')
    }
    .width('100%')
    .padding(Dimens.page)
    .alignItems(HorizontalAlign.Start)

    if (this.confirmUnbind) {
      Column() {
        Column({ space: 12 }) {
          Text('确认解绑？').fontSize(17).fontWeight(FontWeight.Medium).fontColor(Sky.text)
          Text('解绑后需要重新扫码才能使用，云端任务会停止。').fontSize(13).fontColor(Sky.textDim)
          Row({ space: 10 }) {
            Button('取消')
              .layoutWeight(1).height(42).fontColor(Sky.text)
              .backgroundColor(Color.Transparent).borderWidth(1).borderColor(Sky.outline)
              .onClick(() => { this.confirmUnbind = false; })
            Button('确认解绑')
              .layoutWeight(1).height(42).fontColor(Sky.void).backgroundColor(Sky.alert)
              .onClick(async () => {
                this.confirmUnbind = false;
                await this.doUnbind();
              })
          }
          .width('100%')
        }
        .width('86%')
        .padding(20)
        .borderRadius(Dimens.radius)
        .backgroundColor(Sky.surface)
      }
      .width('100%').height('100%')
      .backgroundColor('#CC050914')
      .justifyContent(FlexAlign.Center)
    }
    }
    .width('100%')
    .height('100%')
  }

  private async doUnbind(): Promise<void> {
    const token: string | null = await Credential.token();
    const api: ApiClient = new ApiClient();
    if (token !== null) {
      api.setToken(token);
    }
    TunnelBridge.stop();
    await api.unbind();
    await Credential.clear();
    this.onUnbind();
  }

  @Builder
  ToggleRow(label: string, hint: string, checked: boolean, onChange: (value: boolean) => void) {
    Row() {
      Column({ space: 2 }) {
        Text(label).fontSize(14).fontColor(Sky.text)
        Text(hint).fontSize(12).fontColor(Sky.textDim)
      }
      .layoutWeight(1)
      .alignItems(HorizontalAlign.Start)

      Toggle({ type: ToggleType.Switch, isOn: checked })
        .selectedColor(Sky.star)
        .onChange((value: boolean) => { onChange(value); })
    }
    .width('100%')
    .padding({ top: 6, bottom: 6 })
  }
}
