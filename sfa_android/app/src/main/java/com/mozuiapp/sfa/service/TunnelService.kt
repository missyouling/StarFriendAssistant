package com.mozuiapp.sfa.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.net.ConnectivityManager
import android.net.Network
import android.os.Build
import android.os.IBinder

/**
 * 前台服务 + 静音音频保活。
 *
 * 关键约束：
 *  - targetSdk 34 必须声明并显式传入 mediaPlayback 类型，否则 startForeground 直接抛异常；
 *  - 只用 AudioTrack 写入静音 PCM，**不申请音频焦点**，不影响用户其它播放；
 *  - 采样率取 8 kHz 单声道，功耗与内存都可忽略。
 */
class TunnelService : Service() {

    private var track: AudioTrack? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val notification: Notification = Notification.Builder(this, CHANNEL)
            .setContentTitle("星友助手")
            .setContentText("隧道保活中")
            .setSmallIcon(android.R.drawable.stat_sys_download_done)
            .setOngoing(true)
            .build()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
        startSilence()
        watchNetwork()
        return START_STICKY
    }

    private fun startSilence() {
        if (track != null) return
        val sampleRate = 8000
        val buffer = ShortArray(sampleRate / 2)
        val audio = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                    .build()
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(sampleRate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build()
            )
            .setTransferMode(AudioTrack.MODE_STATIC)
            .setBufferSizeInBytes(buffer.size * 2)
            .build()
        // 不调用 requestAudioFocus：避免打断手机正在播放的音乐
        audio.write(buffer, 0, buffer.size)
        audio.setLoopPoints(0, buffer.size, -1)
        audio.play()
        track = audio
        @Suppress("DEPRECATION")
        (getSystemService(Context.AUDIO_SERVICE) as AudioManager).mode = AudioManager.MODE_NORMAL
    }

    /**
     * 监听网络切换：Wi-Fi ↔ 蜂窝、断网恢复时通知 frpc 重连。
     *
     * frpc 自己的心跳（10s 间隔 / 30s 超时）只能发现"死连接"，
     * 但切网后旧 TCP 句柄仍占着，必须显式触发一次重启才能立刻恢复。
     */
    private fun watchNetwork() {
        if (networkCallback != null) return
        val manager = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                notifyReconnect()
            }

            override fun onLost(network: Network) {
                notifyReconnect()
            }
        }
        runCatching { manager.registerDefaultNetworkCallback(callback) }
        networkCallback = callback
    }

    private fun notifyReconnect() {
        val intent = Intent(ACTION_NETWORK_CHANGED).setPackage(packageName)
        sendBroadcast(intent)
    }

    private fun createChannel() {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (manager.getNotificationChannel(CHANNEL) == null) {
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL, "隧道保活", NotificationManager.IMPORTANCE_LOW)
            )
        }
    }

    override fun onDestroy() {
        networkCallback?.let { callback ->
            runCatching {
                (getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager)
                    .unregisterNetworkCallback(callback)
            }
        }
        networkCallback = null
        runCatching { track?.stop(); track?.release() }
        track = null
        super.onDestroy()
    }

    companion object {
        private const val CHANNEL = "sfa_tunnel"
        private const val NOTIFICATION_ID = 1001

        /** 网络变化广播：由 UI 层订阅，决定是否自动重启隧道。 */
        const val ACTION_NETWORK_CHANGED = "com.mozuiapp.sfa.NETWORK_CHANGED"

        fun start(context: Context) {
            val intent = Intent(context, TunnelService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun stop(context: Context) {
            context.stopService(Intent(context, TunnelService::class.java))
        }
    }
}
