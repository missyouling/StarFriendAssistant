import { Color2 } from '../common/Theme';

/**
 * 图标：SVG + fillColor。
 *
 * 为什么不用 SymbolGlyph：$r('sys.symbol.ohos_xxx') 的符号名跨 SDK 版本不一致，
 * 写错直接编译失败（Unknown resource name）。SVG 放在 resources/base/media 下，
 * 零系统资源依赖，高分屏锐利，且能通过 fillColor 统一着色。
 */
@Component
export struct AppIcon {
  @Prop kind: string = 'link';
  @Prop iconSize: number = 22;
  @Prop color: string = Color2.label;

  private source(): Resource {
    if (this.kind === 'link') {
      return $r('app.media.ic_link');
    }
    if (this.kind === 'play') {
      return $r('app.media.ic_play');
    }
    // Gate 24B：底部「种植」Tab 图标（SF Symbols 线性嫩芽，统一 1.8 线宽 / 圆角端点）
    if (this.kind === 'sprout') {
      return $r('app.media.ic_sprout');
    }
    if (this.kind === 'logs') {
      return $r('app.media.ic_logs');
    }
    if (this.kind === 'scan') {
      return $r('app.media.ic_scan');
    }
    if (this.kind === 'settings') {
      return $r('app.media.ic_settings');
    }
    if (this.kind === 'back') {
      return $r('app.media.ic_back');
    }
    if (this.kind === 'chevron') {
      return $r('app.media.ic_chevron_right');
    }
    if (this.kind === 'stop') {
      return $r('app.media.ic_stop');
    }
    if (this.kind === 'restart') {
      return $r('app.media.ic_restart');
    }
    if (this.kind === 'trash') {
      return $r('app.media.ic_trash');
    }
    if (this.kind === 'pause') {
      return $r('app.media.ic_pause');
    }
    if (this.kind === 'power') {
      return $r('app.media.ic_power');
    }
    if (this.kind === 'collect') {
      return $r('app.media.ic_collect');
    }
    // Gate 15A：底部「聊天」Tab 图标（Apple 风对话气泡，纯 fill SVG，统一线性权重）
    if (this.kind === 'chat') {
      return $r('app.media.ic_chat');
    }
    // Gate 15B：聊天列表 / 详情页单色线性矢量图标（搜索、表情、相册、键盘）
    if (this.kind === 'search') {
      return $r('app.media.ic_search');
    }
    if (this.kind === 'smile') {
      return $r('app.media.ic_smile');
    }
    if (this.kind === 'keyboard') {
      return $r('app.media.ic_keyboard');
    }
    if (this.kind === 'image') {
      return $r('app.media.ic_image');
    }
    // Gate 10E：日/月主题切换与日志一键复制（全部纯 fill SVG）
    if (this.kind === 'sun') {
      return $r('app.media.ic_sun');
    }
    if (this.kind === 'moon') {
      return $r('app.media.ic_moon');
    }
    // Gate 12B：三态主题的自动日夜自适应图标（纯 fill SVG）
    if (this.kind === 'auto') {
      return $r('app.media.ic_theme_auto');
    }
    if (this.kind === 'copy') {
      return $r('app.media.ic_copy');
    }
    // Gate 10G：纯净左箭头返回图标（无按钮外壳）
    if (this.kind === 'arrowLeft') {
      return $r('app.media.ic_arrow_left');
    }
    return $r('app.media.ic_link');
  }

  build() {
    Image(this.source())
      .width(this.iconSize)
      .height(this.iconSize)
      .fillColor(this.color)
      .objectFit(ImageFit.Contain)
  }
}
