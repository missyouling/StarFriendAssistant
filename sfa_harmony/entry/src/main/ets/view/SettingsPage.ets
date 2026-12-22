import { Color2, Type, Radius, Space } from '../common/Theme';
import { AppIcon } from './Icons';
import { ApiClient, ApiGuard } from '../service/ApiClient';
import { Credential } from '../service/Credential';
import { UserSettings, UserSettingsView } from '../model/Models';

/**
 * 设置页（Gate 8E 精修 + Gate 10D 解绑 + Gate 10E 精简）：
 *  - 去掉顶部大标题「设置」，左上角仅保留纯图标返回（Gate 10G：去掉按钮背景与边框，
 *    直接呈现纯 fill 左箭头 ic_arrow_left.svg，保留 40×40 点击热区），点击稳定返回连接页；
 *  - 卡片顺序：调试地址与端口 → 后台保活与自动重连（主题切换已迁至连接页右上角日月图标）；
 *  - 最底部独立通栏全宽「解除隧道绑定」按钮（不在任何卡片内，柔和危险色风格 + 二次确认弹窗），
 *    确认后由上层调用服务端解绑、停隧道与保活、置 desired_tunnel_on=false、清除本地凭证。
 */
/** Gate 14G：独立开关行组件（@Prop 随父 @State 变化刷新，修复异步加载服务端偏好后开关停在默认值）。 */
@Component
struct SettingToggleRow {
  label: string = '';
  hint: string = '';
  @Prop checked: boolean = false;
  onChange: (value: boolean) => void = () => {};

  build() {
    Row({ space: Space.x3 }) {
      Column({ space: 2 }) {
        Text(this.label).fontSize(Type.body).fontColor(Color2.label)
        Text(this.hint).fontSize(Type.micro).fontColor(Color2.labelTertiary)
      }
      .layoutWeight(1)
      .alignItems(HorizontalAlign.Start)

      Toggle({ type: ToggleType.Switch, isOn: this.checked })
        .selectedColor(Color2.accent)
        .onChange((value: boolean) => { this.onChange(value); })
    }
    .width('100%')
    .padding({ left: Space.x4, right: Space.x4, top: Space.x3, bottom: Space.x3 })
  }
}

@Component
export struct SettingsPage {
  @Link hostIp: string;
  @Link port: string;
  @Link keepAliveAudio: boolean;
  @Link keepAliveLocation: boolean;
  @Link autoReconnect: boolean;
  @Prop bound: boolean;

  /** Gate 13D：邮件通知订阅（与 Web user_settings 双向同步；仅系统维护通知默认开启）。 */
  @State private notifyMaintenance: boolean = true;
  @State private notifyTaskReport: boolean = false;
  @State private notifyTunnelOffline: boolean = false;
  @State private notifyTunnelOnline: boolean = false;
  @State private notifyTaskError: boolean = false;
  /** Gate 13D：界面偏好 —— Web 侧边栏是否显示「连接向导」（仅影响 Web 端）。 */
  @State private showOnboardingNav: boolean = true;
  @State private smtpReady: boolean = true;
  @State private syncNote: string = '';
  private settingsApi: ApiClient = new ApiClient();
  private settingsLoading: boolean = false;

  aboutToAppear(): void {
    this.loadRemoteSettings();
  }

  /** 读取云端用户设置（失败保持默认，不阻断设置页使用）。 */
  private async loadRemoteSettings(): Promise<void> {
    if (this.settingsLoading) {
      return;
    }
    this.settingsLoading = true;
    try {
      const token: string | null = await Credential.token();
      if (token === null || token.length === 0) {
        this.syncNote = '';
        this.settingsLoading = false;
        return;
      }
      this.settingsApi.setToken(token);
      const view: UserSettingsView = await this.settingsApi.userSettings();
      if (view.ok) {
        const s: UserSettings = view.settings;
        this.notifyMaintenance = s.notify_maintenance;
        this.notifyTaskReport = s.notify_task_report;
        this.notifyTunnelOffline = s.notify_tunnel_offline;
        this.notifyTunnelOnline = s.notify_tunnel_online;
        this.notifyTaskError = s.notify_task_error;
        this.showOnboardingNav = s.show_onboarding_nav;
        this.smtpReady = view.smtp_ready;
        this.syncNote = '';
      }
    } catch (error) {
      const text: string = (error as Error).message;
      if (ApiGuard.isMaintenance(text)) {
        this.syncNote = '系统维护中，暂时无法读取云端偏好';
      } else if (ApiGuard.isBanned(text)) {
        this.syncNote = '账号受限，暂时无法读取云端偏好';
      } else {
        this.syncNote = '离线：稍后重试即可同步云端偏好';
      }
    }
    this.settingsLoading = false;
  }

  /** 保存单个开关到云端（失败给出轻提示，绝不弹错误 Toast）。 */
  private async saveFlag(field: string, value: boolean): Promise<void> {
    let token: string | null = null;
    try {
      token = await Credential.token();
    } catch (error) {
      token = null;
    }
    if (token === null || token.length === 0) {
      this.syncNote = '未绑定设备：更改暂未同步到云端';
      return;
    }
    this.settingsApi.setToken(token);
    try {
      if (field === 'notify_maintenance') {
        await this.settingsApi.patchNotifyMaintenance(value);
      } else if (field === 'notify_task_report') {
        await this.settingsApi.patchNotifyTaskReport(value);
      } else if (field === 'notify_tunnel_offline') {
        await this.settingsApi.patchNotifyTunnelOffline(value);
      } else if (field === 'notify_tunnel_online') {
        await this.settingsApi.patchNotifyTunnelOnline(value);
      } else if (field === 'notify_task_error') {
        await this.settingsApi.patchNotifyTaskError(value);
      } else if (field === 'show_onboarding_nav') {
        await this.settingsApi.patchShowOnboardingNav(value);
      }
      this.syncNote = '已同步到云端';
    } catch (error) {
      const text: string = (error as Error).message;
      if (ApiGuard.isMaintenance(text)) {
        this.syncNote = '系统维护中，稍后会自动重试保存';
      } else if (ApiGuard.isBanned(text)) {
        this.syncNote = '账号受限，暂时无法保存';
      } else {
        this.syncNote = '保存失败，请稍后重试';
      }
    }
  }

  onBack: () => void = () => {};
  onKeepAliveChange: (audio: boolean, location: boolean) => void = () => {};
  onUnbind: () => void = () => {};

  /** Gate 10E：解除隧道绑定二次确认弹窗（不可撤销，确认后恢复未绑定态）。 */
  private confirmUnbind(): void {
    AlertDialog.show({
      title: '解除隧道绑定',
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
      // Gate 10G：顶栏仅纯左箭头图标，去掉圆圈/按钮背景与边框（保留 40×40 点击热区）
      Row() {
        Row() {
          AppIcon({ kind: 'arrowLeft', iconSize: 22, color: Color2.label })
        }
        .width(40)
        .height(40)
        .justifyContent(FlexAlign.Center)
        .alignItems(VerticalAlign.Center)
        .backgroundColor(Color.Transparent)
        .accessibilityText('返回连接页')
        .hitTestBehavior(HitTestMode.Block)
        .onClick(() => { this.onBack(); })
      }
      .width('100%')
      .height(50)
      .alignItems(VerticalAlign.Center)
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

              Text('无线调试端口默认 42555，修改后返回会自动重启隧道。')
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
              SettingToggleRow({
              label: '音频长任务保活',
              hint: '维持后台音频会话，息屏不断连',
              checked: this.keepAliveAudio,
              onChange: (value: boolean) => {
                  this.keepAliveAudio = value;
                  this.onKeepAliveChange(value, this.keepAliveLocation);
                }
              })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              SettingToggleRow({
              label: '定位长任务保活',
              hint: '仅模糊定位维持长任务',
              checked: this.keepAliveLocation,
              onChange: (value: boolean) => {
                  this.keepAliveLocation = value;
                  this.onKeepAliveChange(this.keepAliveAudio, value);
                }
              })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              SettingToggleRow({
              label: '自动重连隧道',
              hint: '断网或切网后自动恢复',
              checked: this.autoReconnect,
              onChange: (value: boolean) => {
                  this.autoReconnect = value;
                }
              })
            }
            .width('100%')
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })
          }
          .width('100%')

          // 分组 3（Gate 13D）：邮件通知 —— 与 Web「设置 → 邮件通知」100% 同源
          Column({ space: Space.x2 }) {
            this.GroupLabel('邮件通知')
            Column() {
              SettingToggleRow({
              label: '系统维护通知',
              hint: '系统开启或结束维护时通知（默认开启）',
              checked: this.notifyMaintenance,
              onChange: (value: boolean) => {
                  this.notifyMaintenance = value;
                  this.saveFlag('notify_maintenance', value);
                }
              })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              SettingToggleRow({
              label: '任务完成报告',
              hint: '每轮种植/订单任务完成后的执行报告',
              checked: this.notifyTaskReport,
              onChange: (value: boolean) => {
                  this.notifyTaskReport = value;
                  this.saveFlag('notify_task_report', value);
                }
              })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              SettingToggleRow({
              label: '隧道离线告警',
              hint: '隧道意外离线持续达到阈值时告警',
              checked: this.notifyTunnelOffline,
              onChange: (value: boolean) => {
                  this.notifyTunnelOffline = value;
                  this.saveFlag('notify_tunnel_offline', value);
                }
              })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              SettingToggleRow({
              label: '隧道恢复上线',
              hint: '离线后恢复上线时通知',
              checked: this.notifyTunnelOnline,
              onChange: (value: boolean) => {
                  this.notifyTunnelOnline = value;
                  this.saveFlag('notify_tunnel_online', value);
                }
              })
              Divider().color(Color2.separator).margin({ left: Space.x4 })
              SettingToggleRow({
              label: '任务异常告警',
              hint: '任务异常或自愈进入退避时告警',
              checked: this.notifyTaskError,
              onChange: (value: boolean) => {
                  this.notifyTaskError = value;
                  this.saveFlag('notify_task_error', value);
                }
              })
            }
            .width('100%')
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })

            if (!this.smtpReady) {
              Text('管理员未配置 SMTP，开启后暂时无法收到通知邮件')
                .fontSize(Type.micro)
                .fontColor(Color2.warn)
                .width('100%')
                .padding({ left: Space.x1 })
            }
          }
          .width('100%')

          // 分组 4（Gate 13D）：界面偏好 —— 仅控制 Web 端侧边栏
          Column({ space: Space.x2 }) {
            this.GroupLabel('界面偏好')
            Column() {
              SettingToggleRow({
              label: 'Web 侧边栏显示连接向导',
              hint: '仅控制网页端侧边栏菜单；不影响 App 任何功能',
              checked: this.showOnboardingNav,
              onChange: (value: boolean) => {
                  this.showOnboardingNav = value;
                  this.saveFlag('show_onboarding_nav', value);
                }
              })
            }
            .width('100%')
            .borderRadius(Radius.card)
            .backgroundColor(Color2.surface)
            .border({ width: 1, color: Color2.hairline })
          }
          .width('100%')

          if (this.syncNote.length > 0) {
            Text(this.syncNote)
              .fontSize(Type.micro)
              .fontColor(Color2.labelTertiary)
              .width('100%')
              .padding({ left: Space.x1 })
          }

          // Gate 14G：解除隧道绑定移入 Scroll 内容最下方，随页面自然滚动，不再吸底遮挡
          if (this.bound) {
            Text('解除隧道绑定')
              .fontSize(Type.body)
              .fontWeight(FontWeight.Medium)
              .fontColor(Color2.danger)
              .textAlign(TextAlign.Center)
              .width('100%')
              .height(48)
              .borderRadius(Radius.field)
              .backgroundColor(Color2.dangerSoft)
              .border({ width: 1, color: Color2.hairline })
              .accessibilityText('解除隧道绑定')
              .onClick(() => { this.confirmUnbind(); })
          }

          Blank().height(Space.x4)
        }
        .width('100%')
        .padding({ bottom: Space.x8 })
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


}
