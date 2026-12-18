import { hilog } from '@kit.PerformanceAnalysisKit';
import frpcbridge from 'libfrpcbridge.so';
import { Redactor } from '../common/Redactor';
import {
  BridgeConfig, Metas, ProbePayload, StartPayload, StatusPayload,
  TunnelParams, TunnelPhase, TunnelSnapshot,
} from '../model/Models';

const TAG: string = 'SfaTunnel';
const DOMAIN: number = 0x0001;

/**
 * libfrpcbridge.so 的 ArkTS 封装。
 *
 * 所有方法返回 JSON 字符串（Go 侧设计如此），这里负责解析与错误归一化。
 * 运行态以 status() 为唯一真值——Start() 成功只代表协程已拉起，不代表已连上。
 */
export class TunnelBridge {
  static start(params: TunnelParams, localPort: number, cacheDir: string): TunnelSnapshot {
    // Gate 7C 修复：params 可能来自旧版 AssetStore（缺 tunnel_token/metadatas），
    // 先整体归一化，任何字段都不会是 undefined。
    const safe: TunnelParams = TunnelParams.normalize(params);
    const config: BridgeConfig = new BridgeConfig();
    config.server_addr = safe.server;
    config.server_port = safe.server_port;
    config.user = safe.user;
    config.secret = safe.secret;
    config.tls = safe.tls;
    config.remote_port = safe.remote_port;
    config.local_ip = safe.local_ip.length > 0 ? safe.local_ip : '127.0.0.1';
    config.local_port = localPort;
    config.cache_dir = cacheDir;
    // 顶层 metadatas 必须有 secret（+ Gate 7B 的每设备 tunnel_token）：
    // frpc 的 Login 回调只读 content.metas，只写 proxy_metadatas 会被判为"凭据无效"。
    const loginMetas: Metas = new Metas();
    loginMetas.secret = safe.secret;
    if (safe.metadatas.token.length > 0) {
      loginMetas.token = safe.metadatas.token;
    } else if (safe.tunnel_token.length > 0) {
      loginMetas.token = safe.tunnel_token;
    }
    // Gate 8F：纯插件模式（存在 metadatas.token / secret）下忽略本地旧缓存里残留的
    // 非空全局 auth.token —— 新 frps 无静态 token，带 auth.token 会直接报 token mismatch 被拒。
    const pluginMode: boolean = loginMetas.token.length > 0 || loginMetas.secret.length > 0;
    config.token = pluginMode ? '' : safe.token;
    config.metadatas = loginMetas;
    config.proxy_metadatas = safe.proxy_metadatas;

    const raw: string = frpcbridge.start(JSON.stringify(config));
    const parsed: StartPayload = JSON.parse(raw) as StartPayload;
    const probe: string = TunnelBridge.describeProbe(parsed.probe);
    const snapshot: TunnelSnapshot = new TunnelSnapshot();
    snapshot.probe = probe;
    if (parsed.ok !== true) {
      snapshot.phase = TunnelPhase.FAILED;
      const errText: string = typeof parsed.error === 'string' ? parsed.error : '';
      snapshot.error = Redactor.clean(errText.length > 0 ? errText : '隧道启动失败');
      return snapshot;
    }
    snapshot.phase = TunnelPhase.RUNNING;
    snapshot.since = Math.floor(Date.now() / 1000);
    return snapshot;
  }

  private static describeProbe(probe: ProbePayload | undefined): string {
    if (probe === undefined || probe === null) {
      return '';
    }
    const target: string = typeof probe.target === 'string' ? probe.target : '';
    if (target.length === 0) {
      return '';
    }
    const elapsed: number = typeof probe.elapsed === 'number' ? probe.elapsed : 0;
    const errText: string = typeof probe.error === 'string' ? probe.error : '';
    return probe.ok
      ? '本机探测 ' + target + ' 可达（' + elapsed + 'ms）'
      : '本机探测 ' + target + ' 失败：' + errText + '（' + elapsed + 'ms）';
  }

  static stop(): void {
    try {
      frpcbridge.stop();
    } catch (error) {
      hilog.warn(DOMAIN, TAG, 'stop failed: %{public}s', Redactor.clean(String(error)));
    }
  }

  /** 回读真实运行态。UI 每次回前台或切回连接页都调一次。 */
  static status(): TunnelSnapshot {
    try {
      const raw: string = frpcbridge.status();
      const parsed: StatusPayload = JSON.parse(raw) as StatusPayload;
      const snapshot: TunnelSnapshot = new TunnelSnapshot();
      const since: number = typeof parsed.since === 'number' ? parsed.since : 0;
      const errText: string = typeof parsed.error === 'string' ? parsed.error : '';
      snapshot.since = since;
      snapshot.error = Redactor.clean(errText);
      snapshot.upBytes = typeof parsed.up_bytes === 'number' ? parsed.up_bytes : 0;
      snapshot.downBytes = typeof parsed.down_bytes === 'number' ? parsed.down_bytes : 0;
      if (parsed.running) {
        snapshot.phase = TunnelPhase.RUNNING;
      } else {
        snapshot.phase = errText.length > 0 ? TunnelPhase.FAILED : TunnelPhase.STOPPED;
      }
      return snapshot;
    } catch (error) {
      return new TunnelSnapshot();
    }
  }

  static recentLog(cacheDir: string, lines: number): string {
    try {
      return Redactor.clean(frpcbridge.recentLog(cacheDir, lines));
    } catch (error) {
      return '';
    }
  }

  /** 只挑出与"拨号本机端口"相关的行：比 App 自身探测更权威。 */
  static dialSummary(cacheDir: string): string {
    const raw: string = TunnelBridge.recentLog(cacheDir, 200);
    if (raw.length === 0) {
      return '';
    }
    const keys: string[] = ['dial', 'refused', 'start error', 'proxy', 'connect to local'];
    const hits: string[] = raw.split('\n').filter((line: string) => {
      const lower: string = line.toLowerCase();
      return keys.some((key: string) => lower.includes(key));
    });
    return hits.slice(Math.max(0, hits.length - 6)).join('\n');
  }

  static diagnose(host: string, port: number): string {
    try {
      const raw: string = frpcbridge.diagnose(host, port);
      const parsed: ProbePayload = JSON.parse(raw) as ProbePayload;
      const rawTarget: string = typeof parsed.target === 'string' ? parsed.target : '';
      const target: string = rawTarget.length > 0 ? rawTarget : (host + ':' + port);
      const elapsed: number = typeof parsed.elapsed === 'number' ? parsed.elapsed : 0;
      const errText: string = typeof parsed.error === 'string' ? parsed.error : '';
      return parsed.ok
        ? target + ' 可达 (' + elapsed + 'ms)'
        : target + ' 不可达：' + errText + ' (' + elapsed + 'ms)';
    } catch (error) {
      return host + ':' + port + ' 探测失败';
    }
  }
}
