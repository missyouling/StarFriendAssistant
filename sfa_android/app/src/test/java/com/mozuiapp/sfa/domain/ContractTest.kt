package com.mozuiapp.sfa.domain

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class TicketParserTest {
    private val ticket = "a1".repeat(16)

    @Test
    fun parsesPrefixedTicket() {
        assertEquals(ticket, TicketParser.parse("sfa://bind/" + ticket))
    }

    @Test
    fun parsesBareTicket() {
        assertEquals(ticket, TicketParser.parse(ticket))
    }

    @Test
    fun parsesTicketEmbeddedInText() {
        val raw = "扫码结果：sfa://bind/" + ticket + " 请勿外传"
        assertEquals(ticket, TicketParser.parse(raw))
    }

    @Test
    fun rejectsGarbage() {
        assertEquals(null, TicketParser.parse(""))
        assertEquals(null, TicketParser.parse("sfa://bind/short"))
        assertEquals(null, TicketParser.parse("https://sky.mozuiapp.com/app/download"))
    }
}

class BridgeJsonTest {
    private val q = '"'
    private val config = TunnelConfig(
        server = "129.225.138.42",
        serverPort = 10001,
        user = "u1",
        secret = "device-secret",
        token = "global-token",
        tls = true,
        remotePort = 10002,
        localIp = "127.0.0.1",
        hdcPort = null,
        metadatas = mapOf("secret" to "device-secret"),
        proxyMetadatas = mapOf("user" to "u1", "secret" to "device-secret"),
    )

    @Test
    fun mapsServerToServerAddr() {
        val json = config.toBridgeJson(localPort = 15555, cacheDir = "/cache")
        assertTrue(json.contains(q + "server_addr" + q + ":" + q + "129.225.138.42" + q))
        assertTrue(json.contains(q + "server_port" + q + ":10001"))
        assertTrue(json.contains(q + "local_port" + q + ":15555"))
        assertTrue(json.contains(q + "tls" + q + ":true"))
        assertTrue(json.contains(q + "remote_port" + q + ":10002"))
    }

    @Test
    fun keepsTokenAndProxyMetadatas() {
        val json = config.toBridgeJson(15555, "/cache")
        assertTrue(json.contains(q + "token" + q + ":" + q + "global-token" + q))
        assertTrue(json.contains(q + "proxy_metadatas" + q))
    }

    @Test
    fun jsonHasNoRawNewline() {
        val tricky = config.copy(secret = "a b")
        assertFalse(tricky.toBridgeJson(1, "/cache").contains("\n"))
    }
}

class RedactorTest {
    private val hex = "a1".repeat(16)

    @Test
    fun hidesLongHex() {
        val text = Redactor.clean("claim 失败 " + hex)
        assertFalse(text.contains(hex))
    }

    @Test
    fun hidesKeyValuePairs() {
        val text = Redactor.clean("secret=abcdef123456 token: zzz")
        assertTrue(text.contains("***"))
        assertFalse(text.contains("abcdef123456"))
        assertFalse(text.contains("zzz"))
    }

    @Test
    fun truncatesLongText() {
        assertTrue(Redactor.clean("x".repeat(500)).length <= 240)
    }

    @Test
    fun stateMapping() {
        assertEquals(TunnelState.UNBOUND, TunnelState.fromLink(online = false, unbound = true))
        assertEquals(TunnelState.ONLINE, TunnelState.fromLink(online = true, unbound = false))
        assertEquals(TunnelState.PAIRED, TunnelState.fromLink(online = false, unbound = false))
    }
}
