import { common } from '@kit.AbilityKit';
import { promptAction } from '@kit.ArkUI';
import { Sky, Dimens } from '../common/Theme';
import { Redactor } from '../common/Redactor';
import { ProbeResult } from '../model/Models';
import { Credential } from '../service/Credential';
import { ApiClient } from '../service/ApiClient';
import { TunnelBridge } from '../service/TunnelBridge';
import { PortProbe } from '../service/PortProbe';
import { AppIcon } from './Icons';

/** 设置页：分组卡片 + 连接诊断收纳 + 系统 Toast 反馈。 */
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
        // ---------- 顶栏 ----------
        Row({ space: 6 }) {
          Button({ type: ButtonType.Circle }) {
            AppIcon({ kind: 'back', iconSize: 20, color: Sky.comet })
          }
          .width(38).height(38)
          .backgroundColor('#1AFFFFFF')
          .onClick(() => { this.onBack(); })

          Text('设置')
            .fontSize(20).fontWeight(FontWeight.Bold).fontColor(Sky.text)
            .layoutWeight(1)
        }
        .width('100%')
        .padding({ top: 8, bottom: 12 })

        Scroll() {
          Column({ space: 16 }) {
            // ---------- 分组 1：调试地址与端口 ----------
            this.SectionTitle('调试地址与端口')
            Column() {
              Column({ space: 10 }) {
                TextInput({ text: this.hostIp, placeholder: '留空走 127.0.0.1' })
                  .type(InputType.Normal)
                  .fontColor(Sky.text)
                  .placeholderColor(Sky.textDim)
                  .backgroundColor('#12FFFFFF')
                  .borderRadius(10)
                  .height(42)
                  .width('100%')
                  .onChange((value: string) => {
                    this.hostIp = value.slice(0, 64);
                  })

                TextInput({ text: this.port, placeholder: '42555' })
                  .type(InputType.Number)
                  .fontColor(Sky.text)
                  .placeholderColor(Sky.textDim)
                  .backgroundColor('#12FFFFFF')
                  .borderRadius(10)
                  .height(42)
                  .width('100%')
                  .onChange((value: string) => {
                    this.port = value.replace(/[^0-9]/g, '').slice(0, 5);
                  })

                Text('鸿蒙「无线调试」页显示宿主机地址，端口默认 42555。修改后返回会自动重启隧道。')
                  .fontSize(11).fontColor(Sky.textDim).width('100%')
              }
            
            }
            .width('100%')
            .padding(14)
            .borderRadius(16)
            .backgroundColor(Sky.surface)
            .border({ width: 1, color: '#14FFFFFF' })

            // ---------- 分组 2：后台与自动重连 ----------
            this.SectionTitle('后台与自动重连')
            Column() {
              Column({ space: 4 }) {
                this.ToggleRow('后台音频保活', '静音前台服务，息屏不中断',
                  this.keepAlive, (value: boolean) => {
                    this.keepAlive = value;
                    this.toast(value ? '已开启保活' : '已关闭保活');
                  })
                Divider().color(Sky.outline).opacity(0.4)
                this.ToggleRow('自动重连隧道', '断网或切换 Wi-Fi/5G 后自动恢复',
                  this.autoReconnect, (value: boolean) => {
                    this.autoReconnect = value;
                    this.toast('设置已保存');
                  })
              }
            
            }
            .width('100%')
            .padding(14)
            .borderRadius(16)
            .backgroundColor(Sky.surface)
            .border({ width: 1, color: '#14FFFFFF' })

            // ---------- 分组 3：连接诊断（折叠） ----------
            this.SectionTitle('连接诊断')
            Column() {
              Column({ space: 10 }) {
                Row() {
                  Text(this.diagOpen ? '收起诊断工具' : '展开诊断工具')
                    .fontSize(13).fontColor(Sky.comet)
                  Blank()
                  if (this.probing) {
                    LoadingProgress().width(16).height(16).color(Sky.comet)
                  }
                }
                .width('100%')
                .onClick(() => {
                  this.diagOpen = !this.diagOpen;
                  if (this.diagOpen && this.probeResults.length === 0) {
                    this.runProbe();
                  }
                })

                if (this.diagOpen) {
                  Button('测试本机调试端口')
                    .width('100%').height(38).fontSize(13)
                    .fontColor(Sky.comet).backgroundColor('#12FFFFFF')
                    .borderRadius(10)
                    .onClick(() => { this.runProbe(); })

                  if (this.probeResults.length > 0) {
                    Column({ space: 4 }) {
                      ForEach(this.probeResults, (item: ProbeResult) => {
                        Text(item.reachable
                          ? item.target + ' 可达 (' + item.elapsedMs + 'ms)'
                          : item.target + ' 不可达：' + item.detail)
                          .fontSize(11)
                          .fontFamily('monospace')
                          .fontColor(item.reachable ? Sky.aurora : Sky.alert)
                          .width('100%')
                      }, (item: ProbeResult) => item.target)

                      if (this.probeVerdict.length > 0) {
                        Text(this.probeVerdict)
                          .fontSize(11).fontColor(Sky.comet).width('100%')
                      }
                      if (this.dialSummary.length > 0) {
                        Text('frpc 拨号记录：').fontSize(11).fontColor(Sky.textDim)
                        Text(this.dialSummary)
                          .fontSize(10).fontFamily('monospace')
                          .fontColor(Sky.alert).width('100%')
                      }
                    }
                    .width('100%')
                  }

                  Divider().color(Sky.outline).opacity(0.4)
                  Text('隧道诊断日志（脱敏）').fontSize(11).fontColor(Sky.textDim).width('100%')
                  Text(this.diagText.length > 0 ? this.diagText : '暂无日志（隧道尚未启动过）')
                    .fontSize(10).fontFamily('monospace')
                    .fontColor(Sky.textDim).width('100%')
                    .constraintSize({ maxHeight: 220 })
                }
              }
            
            }
            .width('100%')
            .padding(14)
            .borderRadius(16)
            .backgroundColor(Sky.surface)
            .border({ width: 1, color: '#14FFFFFF' })

            // ---------- 分组 4：设备管理 ----------
            this.SectionTitle('设备管理')
            Column() {
              Column({ space: 8 }) {
                Button('解绑设备')
                  .width('100%').height(42).fontSize(14)
                  .fontColor(Sky.alert).backgroundColor('#12FFFFFF')
                  .borderRadius(10)
                  .onClick(() => { this.confirmUnbind = true; })
                Text('解绑会吊销服务端凭据并清除本机加密存储，需要重新扫码配对。')
                  .fontSize(11).fontColor(Sky.textDim).width('100%')
              }
            
            }
            .width('100%')
            .padding(14)
            .borderRadius(16)
            .backgroundColor(Sky.surface)
            .border({ width: 1, color: '#14FFFFFF' })

            Blank().height(20)
          }
          .width('100%')
          .padding({ bottom: 12 })
        }
        .layoutWeight(1)
        .width('100%')
        .scrollBar(BarState.Off)
        .align(Alignment.Top)
      }
      .width('100%')
      .height('100%')
      .padding({ left: Dimens.page, right: Dimens.page })
      .alignItems(HorizontalAlign.Start)

      if (this.confirmUnbind) {
        Column() {
          Column({ space: 14 }) {
            Text('确认解绑？').fontSize(17).fontWeight(FontWeight.Medium).fontColor(Sky.text)
            Text('解绑后需要重新扫码才能使用，云端任务会停止。')
              .fontSize(13).fontColor(Sky.textDim)
            Row({ space: 10 }) {
              Button('取消')
                .layoutWeight(1).height(42).fontColor(Sky.text)
                .backgroundColor('#12FFFFFF')
                .onClick(() => { this.confirmUnbind = false; })
              Button('确认解绑')
                .layoutWeight(1).height(42).fontColor(Sky.void)
                .backgroundColor(Sky.alert)
                .onClick(() => {
                  this.confirmUnbind = false;
                  this.doUnbind();
                })
            }
            .width('100%')
          }
          .width('84%')
          .padding(20)
          .borderRadius(18)
          .backgroundColor(Sky.surface)
          .border({ width: 1, color: Sky.outline })
        }
        .width('100%').height('100%')
        .backgroundColor('#CC050914')
        .justifyContent(FlexAlign.Center)
      }
    }
    .width('100%')
    .height('100%')
  }

  /** 分组标题：卡片容器由调用方包，Builder 只负责标题，避免 ArkTS 不支持嵌套 Builder。 */
  @Builder
  SectionTitle(title: string) {
    Text(title)
      .fontSize(12)
      .fontColor(Sky.nebula)
      .width('100%')
      .padding({ left: 4 })
  }

  @Builder
  ToggleRow(label: string, hint: string, checked: boolean, onChange: (value: boolean) => void) {
    Row({ space: 12 }) {
      Column({ space: 2 }) {
        Text(label).fontSize(14).fontColor(Sky.text)
        Text(hint).fontSize(11).fontColor(Sky.textDim)
      }
      .layoutWeight(1)
      .alignItems(HorizontalAlign.Start)

      Toggle({ type: ToggleType.Switch, isOn: checked })
        .selectedColor(Sky.star)
        .onChange((value: boolean) => { onChange(value); })
    }
    .width('100%')
    .padding({ top: 8, bottom: 8 })
  }
}
