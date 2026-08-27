package nl.remp.app

/**
 * BLE peripheral role for the phone-to-phone link, plus the foreground service
 * that keeps it alive.
 *
 * Why this is native rather than Dart: flutter_blue_plus is a central-role
 * library. Two handsets that can only scan never find each other, so one side
 * has to advertise, and on Android that means BluetoothLeAdvertiser plus a GATT
 * server.
 *
 * What Android actually allows, and what that costs. These are platform
 * constraints, not choices:
 *
 * - **Permissions.** API 31+ needs BLUETOOTH_ADVERTISE, BLUETOOTH_SCAN and
 *   BLUETOOTH_CONNECT at runtime. BLUETOOTH_SCAN is declared with
 *   `neverForLocation`, which lets the app scan without holding location
 *   permission. That matters: asking a citizen for location access in order to
 *   send an emergency message is a dialog they may refuse.
 * - **Background execution.** Without a foreground service, Doze and app
 *   standby stop the advertiser within minutes. A relay that stops when the
 *   screen locks is not a relay.
 * - **Battery.** ADVERTISE_MODE_BALANCED rather than LOW_LATENCY: low latency
 *   roughly triples the drain for a discovery gain that does not matter when
 *   peers are stationary for minutes at a time.
 * - **Vendor limits.** Some devices cap concurrent GATT connections at 4-7 and
 *   several OEMs kill background services aggressively. The transport treats a
 *   dropped link as normal and reconnects rather than reporting a fault.
 *
 * See docs/research/PHASE0-DECISIONS.md, item D-008.
 */

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothGattServer
import android.bluetooth.BluetoothGattServerCallback
import android.bluetooth.BluetoothGattService
import android.bluetooth.BluetoothManager
import android.bluetooth.le.AdvertiseCallback
import android.bluetooth.le.AdvertiseData
import android.bluetooth.le.AdvertiseSettings
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.os.ParcelUuid
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import java.util.UUID

/** REMP's own GATT service: a link between two copies of this application. */
private val REMP_SERVICE_UUID: UUID = UUID.fromString("b7e0f2a4-3c51-4d7a-9a12-0f5d6c8e1a30")
private val REMP_FRAME_UUID: UUID = UUID.fromString("b7e0f2a4-3c51-4d7a-9a12-0f5d6c8e1a31")

private const val NOTIFICATION_CHANNEL_ID = "remp_relay"
private const val NOTIFICATION_ID = 4711

class RempPeripheral(private val context: Context, private val channel: MethodChannel) :
    MethodChannel.MethodCallHandler {

    private var gattServer: BluetoothGattServer? = null
    private var frameCharacteristic: BluetoothGattCharacteristic? = null
    private val subscribers = mutableSetOf<BluetoothDevice>()

    /** Frames queued while nobody is subscribed. Bounded; the app's outbox is
     *  the durable queue and this is only what is in flight. */
    private val pending = ArrayDeque<ByteArray>()
    private val pendingLimit = 64

    private val advertiseCallback = object : AdvertiseCallback() {
        override fun onStartSuccess(settingsInEffect: AdvertiseSettings) {
            channel.invokeMethod("state", "advertising")
        }

        override fun onStartFailure(errorCode: Int) {
            // Common and recoverable: ADVERTISE_FAILED_TOO_MANY_ADVERTISERS
            // happens when another app holds the slots. Report it rather than
            // retrying blindly.
            channel.invokeMethod("advertiseFailed", errorCode)
        }
    }

    override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "start" -> { start(); result.success(null) }
            "stop" -> { stop(); result.success(null) }
            "send" -> {
                val data = call.arguments as? ByteArray
                if (data == null) {
                    result.error("bad-argument", "send expects a byte array", null)
                } else {
                    result.success(send(data))
                }
            }
            "peerCount" -> result.success(subscribers.size)
            else -> result.notImplemented()
        }
    }

    @SuppressLint("MissingPermission")
    private fun start() {
        val manager = context.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager
        val adapter = manager.adapter ?: run {
            channel.invokeMethod("state", "no-adapter")
            return
        }

        val server = manager.openGattServer(context, serverCallback)
        val characteristic = BluetoothGattCharacteristic(
            REMP_FRAME_UUID,
            BluetoothGattCharacteristic.PROPERTY_NOTIFY or
                BluetoothGattCharacteristic.PROPERTY_WRITE or
                BluetoothGattCharacteristic.PROPERTY_WRITE_NO_RESPONSE,
            BluetoothGattCharacteristic.PERMISSION_WRITE
        )
        val service = BluetoothGattService(REMP_SERVICE_UUID, BluetoothGattService.SERVICE_TYPE_PRIMARY)
        service.addCharacteristic(characteristic)
        server.addService(service)

        gattServer = server
        frameCharacteristic = characteristic

        adapter.bluetoothLeAdvertiser?.startAdvertising(
            AdvertiseSettings.Builder()
                .setAdvertiseMode(AdvertiseSettings.ADVERTISE_MODE_BALANCED)
                .setTxPowerLevel(AdvertiseSettings.ADVERTISE_TX_POWER_MEDIUM)
                .setConnectable(true)
                .build(),
            AdvertiseData.Builder()
                .addServiceUuid(ParcelUuid(REMP_SERVICE_UUID))
                // No device name: it would be a persistent identifier broadcast
                // to everyone in range, which is the tracking surface the
                // privacy requirement says not to create.
                .setIncludeDeviceName(false)
                .build(),
            advertiseCallback
        )

        RelayService.start(context)
    }

    @SuppressLint("MissingPermission")
    private fun stop() {
        val manager = context.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager
        manager.adapter?.bluetoothLeAdvertiser?.stopAdvertising(advertiseCallback)
        gattServer?.close()
        gattServer = null
        frameCharacteristic = null
        subscribers.clear()
        pending.clear()
        RelayService.stop(context)
    }

    @SuppressLint("MissingPermission")
    private fun send(data: ByteArray): Boolean {
        val server = gattServer
        val characteristic = frameCharacteristic
        if (server == null || characteristic == null || subscribers.isEmpty()) {
            enqueue(data)
            return false
        }
        var delivered = false
        for (device in subscribers.toList()) {
            val ok = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                server.notifyCharacteristicChanged(device, characteristic, false, data) ==
                    android.bluetooth.BluetoothStatusCodes.SUCCESS
            } else {
                @Suppress("DEPRECATION")
                characteristic.value = data
                @Suppress("DEPRECATION")
                server.notifyCharacteristicChanged(device, characteristic, false)
            }
            delivered = delivered || ok
        }
        if (!delivered) enqueue(data)
        return delivered
    }

    private fun enqueue(data: ByteArray) {
        pending.addLast(data)
        while (pending.size > pendingLimit) pending.removeFirst()
    }

    private fun flushPending() {
        while (pending.isNotEmpty()) {
            if (!send(pending.first())) return
            pending.removeFirst()
        }
    }

    private val serverCallback = object : BluetoothGattServerCallback() {
        override fun onConnectionStateChange(device: BluetoothDevice, status: Int, newState: Int) {
            if (newState == android.bluetooth.BluetoothProfile.STATE_CONNECTED) {
                subscribers.add(device)
                channel.invokeMethod("peerConnected", device.address)
                flushPending()
            } else {
                subscribers.remove(device)
                channel.invokeMethod("peerDisconnected", device.address)
            }
        }

        @SuppressLint("MissingPermission")
        override fun onCharacteristicWriteRequest(
            device: BluetoothDevice,
            requestId: Int,
            characteristic: BluetoothGattCharacteristic,
            preparedWrite: Boolean,
            responseNeeded: Boolean,
            offset: Int,
            value: ByteArray
        ) {
            if (characteristic.uuid == REMP_FRAME_UUID) {
                channel.invokeMethod("frame", value)
            }
            if (responseNeeded) {
                gattServer?.sendResponse(
                    device, requestId, android.bluetooth.BluetoothGatt.GATT_SUCCESS, offset, null
                )
            }
        }
    }
}

/**
 * Foreground service that keeps the relay alive.
 *
 * The notification text is deliberately honest about what the app is doing with
 * the radio and the battery. A user who does not understand why their phone is
 * warm will kill the app, and then the mesh loses a node exactly when it is
 * needed most.
 */
class RelayService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val manager = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            manager.createNotificationChannel(
                NotificationChannel(
                    NOTIFICATION_CHANNEL_ID,
                    "Noodcommunicatie actief",
                    NotificationManager.IMPORTANCE_LOW
                )
            )
        }
        val notification: Notification = Notification.Builder(this, NOTIFICATION_CHANNEL_ID)
            .setContentTitle("Noodcommunicatie actief")
            .setContentText(
                "Uw telefoon geeft noodberichten door aan toestellen in de buurt. " +
                    "Dit gebruikt Bluetooth en extra accu."
            )
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
            .setOngoing(true)
            .build()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
        // START_STICKY: if Android reclaims us under memory pressure, come back.
        return START_STICKY
    }

    companion object {
        fun start(context: Context) {
            val intent = Intent(context, RelayService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun stop(context: Context) {
            context.stopService(Intent(context, RelayService::class.java))
        }
    }
}
