import { socket } from '@kit.NetworkKit';
import { ProbeResult } from '../model/Models';

const TIMEOUT_MS: number = 1500;
const CONTROL_HOST: string = 'sky.mozuiapp.com';
const CONTROL_PORT: number = 443;

/**
 * 本机调试端口探测（独立于隧道状态机）。
 *
 * 为什么单独做：隧道 status 只反映 frpc 进程是否在跑，不代表它能把流量送进 hdc。
 * 这里直接 TCP 连一次，用 ECONNREFUSED / ETIMEDOUT 区分"端口没监听"与"网络隔离"。
 */
export class PortProbe {
  static async probe(host: string, port: number): Promise<ProbeResult> {
    const target: string = host + ':' + port;
    const started: number = Date.now();
    const tcp: socket.TCPSocket = socket.constructTCPSocketInstance();
    try {
      await tcp.connect({
        address: { address: host, port: port, family: 1 },
        timeout: TIMEOUT_MS,
      });
      tcp.close();
      const ok: ProbeResult = new ProbeResult();
      ok.target = target;
      ok.reachable = true;
      ok.elapsedMs = Date.now() - started;
      ok.detail = 'connected';
      return ok;
    } catch (error) {
      try {
        tcp.close();
      } catch (ignored) {
        // 关闭失败不影响结论
      }
      const failed: ProbeResult = new ProbeResult();
      failed.target = target;
      failed.reachable = false;
      failed.elapsedMs = Date.now() - started;
      failed.detail = PortProbe.classify(String(error));
      return failed;
    }
  }

  private static classify(text: string): string {
    const lower: string = text.toLowerCase();
    if (lower.includes('refused')) {
      return 'ECONNREFUSED（端口未监听）';
    }
    if (lower.includes('timeout') || lower.includes('timed out')) {
      return 'ETIMEDOUT（连接超时）';
    }
    if (lower.includes('unreachable') || lower.includes('no route')) {
      return 'EHOSTUNREACH（主机不可达）';
    }
    return text.slice(0, 120);
  }

  /** 对照组：公网 HTTPS 能通说明出网正常，那么局域网端口 refused 就是真没人监听。 */
  static async control(): Promise<ProbeResult> {
    return PortProbe.probe(CONTROL_HOST, CONTROL_PORT);
  }

  static verdict(results: ProbeResult[]): string {
    if (results.length === 0) {
      return '';
    }
    const control: ProbeResult | undefined =
      results.find((item: ProbeResult) => item.target.startsWith(CONTROL_HOST));
    const targets: ProbeResult[] =
      results.filter((item: ProbeResult) => !item.target.startsWith(CONTROL_HOST));
    if (control !== undefined && !control.reachable) {
      return '容器自身出网异常（对照组不可达），先检查网络权限';
    }
    if (targets.length === 0) {
      return '';
    }
    if (targets.some((item: ProbeResult) => item.reachable)) {
      return '目标端口可达，隧道应能建立；若仍离线请展开诊断日志';
    }
    const allRefused: boolean = targets.every((item: ProbeResult) => item.detail.includes('ECONNREFUSED'));
    return allRefused
      ? '路径可达但端口无人监听：请核对手机「无线调试」当前 IP:端口'
      : '目标不可达：可能被网络隔离，请对照诊断日志确认';
  }
}
