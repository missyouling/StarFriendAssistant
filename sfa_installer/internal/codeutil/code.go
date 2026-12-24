// Package codeutil 提供安装器与 10 分钟接入码 / UDID / hdc 输出相关的纯函数。
//
// 接入口径与 sfa_web 后端（Gate 18D）完全一致：
//   - 接入码：XXXX-XXXX-XXXX，32 字符无歧义字母表（去掉 0/O/1/I），约 60 bit 熵；
//   - UDID：严格 64 位十六进制字符串。
package codeutil

import (
	"regexp"
	"strings"
)

// CodeAlphabet 与后端 services/install_helper.py 的 CODE_ALPHABET 保持一致。
const CodeAlphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

var (
	helperCodeRe = regexp.MustCompile(`(?i)[A-HJ-NP-Z2-9]{4}(?:-[A-HJ-NP-Z2-9]{4})+`)
	udidRe       = regexp.MustCompile(`^[0-9a-fA-F]{64}$`)
	wirelessRe   = regexp.MustCompile(`^\d{1,3}(\.\d{1,3}){3}:\d{1,5}$`)
	nonAlnumRe   = regexp.MustCompile(`[^0-9A-Za-z]`)
)

// ExtractHelperCode 从文件名（或任意路径）中提取 10 分钟接入码。
//
// 不修改 .exe 任何字节：后端只在 Content-Disposition 里把接入码写进下载文件名
// （如「星空助手一键安装_EWCR-JVAR-GD5Q.exe」），安装器启动读自身文件名即可免输码。
// 大小写不敏感（统一规范化为大写），含 0/O/1/I 等歧义字符的串不会被误当接入码。
func ExtractHelperCode(name string) (string, bool) {
	trimmed := strings.TrimSpace(name)
	for _, loc := range helperCodeRe.FindAllStringIndex(trimmed, -1) {
		// 紧跟着字母/数字说明是更长的篡改串（如 ...-GD5Q9），不当作合法接入码
		if loc[1] < len(trimmed) && isASCIIAlnum(trimmed[loc[1]]) {
			continue
		}
		groups := strings.Split(trimmed[loc[0]:loc[1]], "-")
		if len(groups) < 3 {
			continue
		}
		// 英文文件名前缀可能与接入码首组粘连（如 sfa-installer-EWCR-... → LLER-EWCR-JVAR-GD5Q），
		// 统一取最后 3 组作为候选接入码。
		tail := groups[len(groups)-3:]
		code := strings.ToUpper(strings.Join(tail, "-"))
		if ValidCode(code) {
			return code, true
		}
	}
	return "", false
}

func isASCIIAlnum(ch byte) bool {
	return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z')
}

// NormalizeCode 去分隔符并转大写（与服务端 normalize_code 一致）。
func NormalizeCode(code string) string {
	return strings.ToUpper(nonAlnumRe.ReplaceAllString(strings.TrimSpace(code), ""))
}

// FormatCode 把规范化的 12 位字符串排版成 XXXX-XXXX-XXXX。
func FormatCode(code string) string {
	normalized := NormalizeCode(code)
	if len(normalized) != 12 {
		return strings.TrimSpace(code)
	}
	return normalized[0:4] + "-" + normalized[4:8] + "-" + normalized[8:12]
}

// ValidCode 校验规范化后的接入码是否合法（12 位、全部位于无歧义字母表内）。
func ValidCode(code string) bool {
	normalized := NormalizeCode(code)
	if len(normalized) != 12 {
		return false
	}
	for _, ch := range normalized {
		if !strings.ContainsRune(CodeAlphabet, ch) {
			return false
		}
	}
	return true
}

// ValidUDID 校验严格 64 位十六进制 UDID。
func ValidUDID(udid string) bool {
	return udidRe.MatchString(strings.TrimSpace(udid))
}

// NormalizeUDID 去首尾空白（保留原始大小写，后端接受大小写十六进制）。
func NormalizeUDID(udid string) string {
	return strings.TrimSpace(udid)
}

// ValidWirelessAddr 校验无线调试地址 IPv4:端口（如 192.168.1.5:42555）。
func ValidWirelessAddr(addr string) bool {
	return wirelessRe.MatchString(strings.TrimSpace(addr))
}

// ParseUDIDOutput 解析 `hdc shell bm get --udid` 的输出。
//
// 典型输出：`udid of current device is : 61BCBFF0...`（冒号前后可能有空白）。
// 兼容多行输出与前后噪声，但只接受严格 64 位十六进制。
func ParseUDIDOutput(output string) (string, bool) {
	for _, raw := range strings.Split(strings.ReplaceAll(output, "\r\n", "\n"), "\n") {
		line := strings.TrimSpace(raw)
		if line == "" {
			continue
		}
		candidate := ""
		if idx := strings.LastIndex(line, ":"); idx >= 0 {
			candidate = strings.TrimSpace(line[idx+1:])
		} else {
			candidate = line
		}
		candidate = strings.ReplaceAll(candidate, " ", "")
		if ValidUDID(candidate) {
			return candidate, true
		}
	}
	return "", false
}

// ParseTargetsOutput 解析 `hdc list targets` 输出（过滤空行与 [Empty]）。
func ParseTargetsOutput(output string) []string {
	var targets []string
	for _, raw := range strings.Split(strings.ReplaceAll(output, "\r\n", "\n"), "\n") {
		line := strings.TrimSpace(raw)
		if line == "" || strings.Contains(strings.ToLower(line), "[empty]") {
			continue
		}
		targets = append(targets, line)
	}
	return targets
}
