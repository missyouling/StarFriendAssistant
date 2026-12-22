/** Gate 15A：聊天头像（优先拉取服务端确定性 SVG，失败优雅降级为本地首字色块；支持在线绿点）。 */
import { Color2, Type } from '../common/Theme';
import { ChatService } from '../service/ChatService';

@Component
export struct ChatAvatar {
  @Prop seed: string = '';
  @Prop name: string = '';
  @Prop avatarSize: number = 44;
  @Prop showOnline: boolean = false;
  @Prop online: boolean = false;
  @State private failed: boolean = false;

  private avatarUrl(): string {
    if (this.seed.length === 0) {
      return '';
    }
    const encoded: string = encodeURIComponent(this.seed);
    return ChatService.publicBase() + '/api/v1/avatar/' + encoded + '.svg';
  }

  private initial(): string {
    const text: string = this.name.length > 0 ? this.name : this.seed;
    return text.length > 0 ? text.slice(0, 1) : '友';
  }

  private fallbackColor(): string {
    const palette: string[] = ['#0071E3', '#248A3D', '#B25000', '#7D3C98', '#C2185B', '#00838F',
      '#5D4037', '#3F51B5'];
    const text: string = this.seed.length > 0 ? this.seed : this.name;
    let sum: number = 0;
    for (let i = 0; i < text.length; i++) {
      sum = (sum * 31 + text.charCodeAt(i)) % 100003;
    }
    return palette[sum % palette.length];
  }

  build() {
    Stack({ alignContent: Alignment.BottomEnd }) {
      if (!this.failed && this.seed.length > 0) {
        Image(this.avatarUrl())
          .width(this.avatarSize)
          .height(this.avatarSize)
          .objectFit(ImageFit.Cover)
          .borderRadius(this.avatarSize * 0.28)
          .onError(() => {
            this.failed = true;
          })
      } else {
        Text(this.initial())
          .fontSize(this.avatarSize * 0.4)
          .fontWeight(FontWeight.Medium)
          .fontColor('#FFFFFF')
          .textAlign(TextAlign.Center)
          .width(this.avatarSize)
          .height(this.avatarSize)
          .borderRadius(this.avatarSize * 0.28)
          .backgroundColor(this.fallbackColor())
      }
      if (this.showOnline) {
        Circle()
          .width(Math.max(9, this.avatarSize * 0.24))
          .height(Math.max(9, this.avatarSize * 0.24))
          .fill(this.online ? Color2.ok : Color2.labelTertiary)
          .stroke(Color2.surface)
          .strokeWidth(2)
      }
    }
    .width(this.avatarSize)
    .height(this.avatarSize)
    .accessibilityText(this.name + (this.showOnline ? (this.online ? ' 在线' : ' 离线') : ''))
  }
}

/** 未读数红点角标（>99 显示 99+）。 */
@Component
export struct UnreadBadge {
  @Prop count: number = 0;
  @Prop fontSize: number = 11;

  build() {
    if (this.count > 0) {
      Text(this.count > 99 ? '99+' : this.count.toString())
        .fontSize(this.fontSize)
        .fontWeight(FontWeight.Medium)
        .fontColor('#FFFFFF')
        .textAlign(TextAlign.Center)
        .constraintSize({ minWidth: 18 })
        .height(18)
        .padding({ left: 5, right: 5 })
        .borderRadius(9)
        .backgroundColor(Color2.danger)
    }
  }
}

/** 通用顶部小标题（群聊 / 花友分区）。 */
@Component
export struct ChatSectionHint {
  @Prop text: string = '';

  build() {
    Text(this.text)
      .fontSize(Type.micro)
      .fontWeight(FontWeight.Medium)
      .fontColor(Color2.labelTertiary)
      .width('100%')
      .padding({ left: 4, top: 8, bottom: 4 })
  }
}
