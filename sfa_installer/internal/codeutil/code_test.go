package codeutil

import "testing"

func TestExtractHelperCode(t *testing.T) {
	cases := []struct {
		name string
		file string
		want string
		ok   bool
	}{
		{"中文文件名内嵌接入码", "星空助手一键安装_EWCR-JVAR-GD5Q.exe", "EWCR-JVAR-GD5Q", true},
		{"英文文件名内嵌接入码", "sfa-installer-EWCR-JVAR-GD5Q.exe", "EWCR-JVAR-GD5Q", true},
		{"小写接入码规范化为大写", "星空助手一键安装_ewcr-jvar-gd5q.exe", "EWCR-JVAR-GD5Q", true},
		{"混合大小写", "StarFriend_ewCr-JVaR-gd5Q.exe", "EWCR-JVAR-GD5Q", true},
		{"无接入码原名", "星空助手一键安装.exe", "", false},
		{"英文原名无接入码", "sfa-installer.exe", "", false},
		{"篡改含歧义字符 O", "星空助手一键安装_EWCR-JVAR-GD5O.exe", "", false},
		{"篡改含歧义字符 0", "星空助手一键安装_EWCR-JVAR-GD50.exe", "", false},
		{"篡改含歧义字符 I", "星空助手一键安装_IWCR-JVAR-GD5Q.exe", "", false},
		{"长度不足", "星空助手一键安装_EWCR-JVAR-GD5.exe", "", false},
		{"长度超出", "星空助手一键安装_EWCR-JVAR-GD5Q9.exe", "", false},
		{"带路径", `C:\Users\me\Downloads\星空助手一键安装_ABCD-EFGH-JKLM.exe`, "ABCD-EFGH-JKLM", true},
		{"数字与字母混合", "星空助手一键安装_2345-6789-ABCD.exe", "2345-6789-ABCD", true},
		{"空文件名", "", "", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := ExtractHelperCode(tc.file)
			if ok != tc.ok || got != tc.want {
				t.Fatalf("ExtractHelperCode(%q) = (%q, %v), want (%q, %v)",
					tc.file, got, ok, tc.want, tc.ok)
			}
		})
	}
}

func TestNormalizeAndFormatCode(t *testing.T) {
	if got := NormalizeCode(" ewcr-jvar-gd5q "); got != "EWCRJVARGD5Q" {
		t.Fatalf("NormalizeCode = %q", got)
	}
	if got := FormatCode("ewcrjvargd5q"); got != "EWCR-JVAR-GD5Q" {
		t.Fatalf("FormatCode = %q", got)
	}
	if !ValidCode("EWCR-JVAR-GD5Q") || ValidCode("EWCR-JVAR-GD5O") || ValidCode("SHORT") {
		t.Fatal("ValidCode 判定异常")
	}
}

func TestValidUDIDAndWirelessAddr(t *testing.T) {
	// 真实样例：61BCBFF0 + A1B2C3D4*7
	udid := "61BCBFF0A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4"
	if !ValidUDID(udid) || !ValidUDID("abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789") {
		t.Fatal("合法 UDID 被拒绝")
	}
	for _, bad := range []string{"", "a63", "z" + udid[1:], udid + "0", udid + "!"} {
		if ValidUDID(bad) {
			t.Fatalf("非法 UDID 被接受：%q", bad)
		}
	}
	for _, ok := range []string{"192.168.1.5:42555", "10.0.0.2:1024", "127.0.0.1:5555"} {
		if !ValidWirelessAddr(ok) {
			t.Fatalf("合法地址被拒绝：%s", ok)
		}
	}
	for _, bad := range []string{"", "192.168.1.5", "abc:1234", "192.168.1.5:", "192.168.1.5:abc"} {
		if ValidWirelessAddr(bad) {
			t.Fatalf("非法地址被接受：%s", bad)
		}
	}
}

func TestParseUDIDOutput(t *testing.T) {
	udid := "61BCBFF0A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4A1B2C3D4"
	cases := []struct {
		name   string
		output string
		want   string
		ok     bool
	}{
		{"标准输出", "udid of current device is : " + udid + "\r\n", udid, true},
		{"冒号后多空格", "udid of current device is :   " + udid, udid, true},
		{"纯 UDID 一行", udid + "\n", udid, true},
		{"前后噪声行", "[Info] connecting...\n" + udid + "\n[OK]\n", udid, true},
		{"空输出", "", "", false},
		{"拒绝设备空列表", "[Empty]\r\n", "", false},
		{"拒绝 63 位", "udid of current device is : " + udid[:63], "", false},
		{"拒绝非十六进制", "udid of current device is : " + "z" + udid[1:], "", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := ParseUDIDOutput(tc.output)
			if ok != tc.ok || got != tc.want {
				t.Fatalf("ParseUDIDOutput(%q) = (%q, %v), want (%q, %v)",
					tc.output, got, ok, tc.want, tc.ok)
			}
		})
	}
}

func TestParseTargetsOutput(t *testing.T) {
	if got := ParseTargetsOutput(""); len(got) != 0 {
		t.Fatalf("空输出应为空列表：%v", got)
	}
	if got := ParseTargetsOutput("[Empty]\r\n"); len(got) != 0 {
		t.Fatalf("[Empty] 应为空列表：%v", got)
	}
	got := ParseTargetsOutput("127.0.0.1:5555\r\n61BCBFF0A1B2C3D4\r\n\r\n")
	if len(got) != 2 || got[0] != "127.0.0.1:5555" || got[1] != "61BCBFF0A1B2C3D4" {
		t.Fatalf("目标解析异常：%v", got)
	}
}
