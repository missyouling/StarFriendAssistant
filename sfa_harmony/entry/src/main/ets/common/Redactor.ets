/**
 * 脱敏：UI 与日志一律经此过滤。
 *
 * 红线：token / secret / server / remote_port 不得出现在任何展示面。
 */
export class Redactor {
  private static readonly PATTERNS: RegExp[] = [
    /(token|secret|password|passwd)\s*[=:]\s*\S+/gi,
    /\b[0-9a-fA-F]{32,}\b/g,
    /\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5}\b/g,
    /\b(remote_?port|server_?port)\s*[=:]\s*\d+/gi,
  ];

  static clean(text: string | undefined): string {
    if (!text) {
      return '';
    }
    let out: string = text;
    for (const pattern of Redactor.PATTERNS) {
      out = out.replace(pattern, (match: string) => {
        const key: string = match.split(/[=:]/)[0].trim();
        return key.length > 0 && key.length < 24 ? key + '=***' : '***';
      });
    }
    return out;
  }
}
