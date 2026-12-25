package hdc

import "strings"

// DiagnosisDefault 未命中具体规则时的通用排查提示。
const DiagnosisDefault = "安装未成功，请复制完整诊断日志发给管理员排查。"

type diagnosisRule struct {
	keys []string
	hint string
}

// 常见鸿蒙 hdc / bm install 错误码与关键字 → 中文排查提示。
// 先匹配精确错误码（9568347 等），再匹配关键字，避免关键字互相覆盖。
var diagnosisRules = []diagnosisRule{
	{
		keys: []string{"9568347"},
		hint: "手机上已安装不同签名的旧版「星空助手」，请先手动卸载旧版后点击「重试」。",
	},
	{
		keys: []string{"9568322", "9568332"},
		hint: "安装包描述文件未包含此设备或签名校验未通过，请复制诊断日志发给管理员。",
	},
	{
		keys: []string{"9568289"},
		hint: "系统权限校验未通过，请复制诊断日志反馈管理员。",
	},
	{
		keys: []string{"device not founded", "connect failed", "failed to connect"},
		hint: "无线调试连接已断开，请保持手机亮屏确认无线调试开启后点击「重试」。",
	},
	{
		keys: []string{"verify failed", "udid", "device not in profile", "not in the profile"},
		hint: "安装包描述文件未包含此设备或签名校验未通过，请复制诊断日志发给管理员。",
	},
	{
		keys: []string{"signature", "inconsistent", "signature inconsistent"},
		hint: "手机上已安装不同签名的旧版「星空助手」，请先手动卸载旧版后点击「重试」。",
	},
	{
		keys: []string{"permission denied", "permission"},
		hint: "系统权限校验未通过，请复制诊断日志反馈管理员。",
	},
}

// Diagnose 根据 hdc / bm install 输出返回中文排查提示（未命中返回 DiagnosisDefault）。
func Diagnose(text string) string {
	lower := strings.ToLower(strings.TrimSpace(text))
	if lower == "" {
		return DiagnosisDefault
	}
	for _, rule := range diagnosisRules {
		for _, key := range rule.keys {
			if strings.Contains(lower, strings.ToLower(key)) {
				return rule.hint
			}
		}
	}
	return DiagnosisDefault
}
