import { common } from '@kit.AbilityKit';
import { promptAction } from '@kit.ArkUI';
import { Color2, Type, Radius, Space } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { ProbeResult } from '../model/Models';
import { Credential } from '../service/Credential';
import { ApiClient } from '../service/ApiClient';
import { TunnelBridge } from '../service/TunnelBridge';
import { PortProbe } from '../service/PortProbe';
import { AppIcon } from './Icons';

/**
 * 设置页：iOS / 鸿蒙原生风格分组列表。
 *
 * 设计依据：
 *  - 分组标题在卡片外（小字 + 次级色），行在卡片内用分割线分隔
 *  - 可跳转行右侧 chevron，开关行右对齐原生 Toggle
 *  - 保存/操作统一系统 Toast
 */
@Component
export struct SettingsPage {
  @Link hostIp: string;
  @Link port: string;
  @Link keepAlive: boolean;
  @Link autoReconnect: boolean;
  @State private confirmUnbind: boolean = false;
  @State private diagOpen: boolean = false;
  @State private probeResults: ProbeResult[] = [];
  @State private probeVerdict: string = '';
  @State private dialSummary: string = '';
  @State private diagText: string = '';
  @State private probing: boolean = false;

  onBack: () => void = () => {};
  onUnbind: () => void = () => {};

  private toast(text: string): void {
    try {
      promptAction.showToast({ message: text, duration: 1500, bottom: '18vp' });
    } catch (error) {
      // Toast 失败不影响业务
    }
  }

  private async runProbe(): Promise<void> {
    this.probing = true;
    try {
      const value: number = Number.parseInt(this.port, 10);
      const targetPort: number = Number.isNaN(value) || value < 1 || value > 65535 ? 42555 : value;
      const list: ProbeResult[] = [];
      list.push(await PortProbe.probe('127.0.0.1', targetPort));
      const host: string = this.hostIp.trim();
      if (host.length > 0 && host !== '127.0.0.1') {
        list.push(await PortProbe.probe(host, targetPort));
      }
      list.push(await PortProbe.control());
      this.probeResults = list;
      this.probeVerdict = PortProbe.verdict(list);
      const cacheDir: string = (getContext(this) as common.UIAbilityContext).cacheDir;
      this.dialSummary = TunnelBridge.dialSummary(cacheDir);
      this.diagText = TunnelBridge.recentLog(cacheDir, 60);
    } catch (error) {
      this.toast('探测失败：' + Redactor.clean((error as Error).message));
    }
    this.probing = false;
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
    this.toast('已解绑');
    this.onUnbind();
  }

  build() {
    Stack() {
      Column() {
        // 顶栏
        Row({ space: Space.x2 }) {
          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'back', iconSize: 19, color: Color2.label })
          }
          .width(36).height(36)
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
            // 分组 1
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

            // 分组 2
            Column({ space: Space.x2 }) {
              this.GroupLabel('后台与自动重连')
              Column() {
                this.ToggleRow('后台音频保活', '静音前台服务，息屏不中断',
                  this.keepAlive, (value: boolean) => {
                    this.keepAlive = value;
                    this.toast(value ? '已开启保活' : '已关闭保活');
                  })
                Divider().color(Color2.separator).margin({ left: Space.x4 })
                this.ToggleRow('自动重连隧道', '断网或切换网络后自动恢复',
                  this.autoReconnect, (value: boolean) => {
                    this.autoReconnect = value;
                    this.toast('设置已保存');
                  })
              }
              .width('100%')
              .borderRadius(Radius.card)
              .backgroundColor(Color2.surface)
              .border({ width: 1, color: Color2.hairline })
            }
            .width('100%')

            // 分组 3
            Column({ space: Space.x2 }) {
              this.GroupLabel('连接诊断')
              Column({ space: Space.x3 }) {
                Row() {
                  Text('诊断工具')
                    .fontSize(Type.body)
                    .fontColor(Color2.label)
                  Blank()
                  Text(this.diagOpen ? '收起' : '展开')
                    .fontSize(Type.caption)
                    .fontColor(Color2.accent)
                  AppIcon({ kind: 'chevron', iconSize: 16, color: Color2.labelTertiary })
                    .margin({ left: Space.x1 })
                }
                .width('100%')
                .onClick(() => {
                  this.diagOpen = !this.diagOpen;
                  if (this.diagOpen && this.probeResults.length === 0) {
                    this.runProbe();
                  }
                })

                if (this.diagOpen) {
                  Divider().color(Color2.separator)

                  Button('测试本机调试端口')
                    .width('100%').height(40).fontSize(Type.caption)
                    .fontColor(Color2.accent).backgroundColor(Color2.raised)
                    .borderRadius(Radius.field)
                    .onClick(() => { this.runProbe(); })

                  if (this.probing) {
                    Row({ space: Space.x2 }) {
                      LoadingProgress().width(13).height(13).color(Color2.accent)
                      Text('探测中…').fontSize(Type.micro).fontColor(Color2.labelSecondary)
                    }
                  }

                  if (this.probeResults.length > 0) {
                    Column({ space: Space.x1 }) {
                      ForEach(this.probeResults, (item: ProbeResult) => {
                        Text(item.reachable
                          ? item.target + ' 可达 (' + item.elapsedMs + 'ms)'
                          : item.target + ' 不可达：' + item.detail)
                          .fontSize(Type.micro)
                          .fontFamily('monospace')
                          .fontColor(item.reachable ? Color2.ok : Color2.danger)
                          .width('100%')
                      }, (item: ProbeResult) => item.target)

                      if (this.probeVerdict.length > 0) {
                        Text(this.probeVerdict)
                          .fontSize(Type.micro).fontColor(Color2.labelSecondary).width('100%')
                      }
                      if (this.dialSummary.length > 0) {
                        Text('frpc 拨号记录')
                          .fontSize(Type.micro).fontColor(Color2.labelTertiary).width('100%')
                        Text(this.dialSummary)
                          .fontSize(Type.micro).fontFamily('monospace')
                          .fontColor(Color2.warn).width('100%')
                      }
                    }
                    .width('100%')
                  }

                  Divider().color(Color2.separator)
                  Text('隧道诊断日志（脱敏）')
                    .fontSize(Type.micro).fontColor(Color2.labelTertiary).width('100%')
                  Text(this.diagText.length > 0 ? this.diagText : '暂无日志（隧道尚未启动过）')
                    .fontSize(Type.micro).fontFamily('monospace')
                    .fontColor(Color2.labelSecondary).width('100%')
                    .constraintSize({ maxHeight: 200 })
                }
              }
              .width('100%')
              .padding(Space.x4)
              .borderRadius(Radius.card)
              .backgroundColor(Color2.surface)
              .border({ width: 1, color: Color2.hairline })
            }
            .width('100%')

            // 分组 4
            Column({ space: Space.x2 }) {
              this.GroupLabel('设备管理')
              Column({ space: Space.x3 }) {
                Row() {
                  Text('解绑设备')
                    .fontSize(Type.body)
                    .fontColor(Color2.danger)
                  Blank()
                  AppIcon({ kind: 'chevron', iconSize: 16, color: Color2.labelTertiary })
                }
                .width('100%')
                .onClick(() => { this.confirmUnbind = true; })

                Text('解绑会吊销服务端凭据并清除本机加密存储，需要重新扫码配对。')
                  .fontSize(Type.micro).fontColor(Color2.labelTertiary).width('100%')
              }
              .width('100%')
              .padding(Space.x4)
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

      if (this.confirmUnbind) {
        Column() {
          Column({ space: Space.x4 }) {
            Text('确认解绑？')
              .fontSize(Type.title).fontWeight(FontWeight.Medium).fontColor(Color2.label)
            Text('解绑后需要重新扫码才能使用，云端任务会停止。')
              .fontSize(Type.caption).fontColor(Color2.labelSecondary)
            Row({ space: Space.x2 }) {
              Button('取消')
                .layoutWeight(1).height(44).fontSize(Type.body).fontColor(Color2.label)
                .backgroundColor(Color2.raised).borderRadius(Radius.field)
                .onClick(() => { this.confirmUnbind = false; })
              Button('确认解绑')
                .layoutWeight(1).height(44).fontSize(Type.body).fontColor('#FFFFFF')
                .backgroundColor(Color2.danger).borderRadius(Radius.field)
                .onClick(() => {
                  this.confirmUnbind = false;
                  this.doUnbind();
                })
            }
            .width('100%')
          }
          .width('86%')
          .padding(Space.x6)
          .borderRadius(Radius.card)
          .backgroundColor(Color2.surface)
          .border({ width: 1, color: Color2.hairline })
        }
        .width('100%').height('100%')
        .backgroundColor('#CC05080F')
        .justifyContent(FlexAlign.Center)
      }
    }
    .width('100%')
    .height('100%')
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
