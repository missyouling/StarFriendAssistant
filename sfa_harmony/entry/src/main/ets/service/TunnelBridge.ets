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
    const config: BridgeConfig = new BridgeConfig();
    config.server_addr = params.server;
    config.server_port = params.server_port;
    config.user = params.user;
    config.secret = params.secret;
    config.token = params.token;
    config.tls = params.tls;
    config.remote_port = params.remote_port;
    config.local_ip = params.local_ip.length > 0 ? params.local_ip : '127.0.0.1';
    config.local_port = localPort;
    config.cache_dir = cacheDir;
    // 顶层 metadatas 必须有 secret（+ Gate 7B 的每设备 tunnel_token）：
    // frpc 的 Login 回调只读 content.metas，只写 proxy_metadatas 会被判为"凭据无效"。
    const loginMetas: Metas = new Metas();
    loginMetas.secret = params.secret;
    if (params.metadatas !== undefined && params.metadatas !== null
      && params.metadatas.token.length > 0) {
      loginMetas.token = params.metadatas.token;
    } else if (params.tunnel_token.length > 0) {
      loginMetas.token = params.tunnel_token;
    }
    config.metadatas = loginMetas;
    config.proxy_metadatas = params.proxy_metadatas;

    const raw: string = frpcbridge.start(JSON.stringify(config));
    const parsed: StartPayload = JSON.parse(raw) as StartPayload;
    const probe: string = TunnelBridge.describeProbe(parsed.probe);
    const snapshot: TunnelSnapshot = new TunnelSnapshot();
    snapshot.probe = probe;
    if (parsed.ok !== true) {
      snapshot.phase = TunnelPhase.FAILED;
      snapshot.error = Redactor.clean(parsed.error.length > 0 ? parsed.error : '隧道启动失败');
      return snapshot;
    }
    snapshot.phase = TunnelPhase.RUNNING;
    snapshot.since = Math.floor(Date.now() / 1000);
    return snapshot;
  }

  private static describeProbe(probe: ProbePayload | undefined): string {
    if (probe === undefined || probe === null || probe.target.length === 0) {
      return '';
    }
    return probe.ok
      ? '本机探测 ' + probe.target + ' 可达（' + probe.elapsed + 'ms）'
      : '本机探测 ' + probe.target + ' 失败：' + probe.error + '（' + probe.elapsed + 'ms）';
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
      snapshot.since = parsed.since;
      snapshot.error = Redactor.clean(parsed.error);
      snapshot.upBytes = typeof parsed.up_bytes === 'number' ? parsed.up_bytes : 0;
      snapshot.downBytes = typeof parsed.down_bytes === 'number' ? parsed.down_bytes : 0;
      if (parsed.running) {
        snapshot.phase = TunnelPhase.RUNNING;
      } else {
        snapshot.phase = parsed.error.length > 0 ? TunnelPhase.FAILED : TunnelPhase.STOPPED;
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
      const target: string = parsed.target.length > 0 ? parsed.target : (host + ':' + port);
      return parsed.ok
        ? target + ' 可达 (' + parsed.elapsed + 'ms)'
        : target + ' 不可达：' + parsed.error + ' (' + parsed.elapsed + 'ms)';
    } catch (error) {
      return host + ':' + port + ' 探测失败';
    }
  }
}
