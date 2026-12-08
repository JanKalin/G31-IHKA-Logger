package si.kalin.ihkalogger

import android.annotation.SuppressLint
import android.bluetooth.*
import android.bluetooth.le.*
import android.content.Context
import android.os.Build
import android.os.ParcelUuid
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.util.UUID
import kotlin.coroutines.resume

@SuppressLint("MissingPermission")
class ObdLinkBleManager(private val context: Context) {

    companion object {
        val SERVICE_UUID: UUID = UUID.fromString("0000fff0-0000-1000-8000-00805f9b34fb")
        val NOTIFY_UUID: UUID  = UUID.fromString("0000fff1-0000-1000-8000-00805f9b34fb")
        val WRITE_UUID: UUID   = UUID.fromString("0000fff2-0000-1000-8000-00805f9b34fb")
        val CCCD_UUID: UUID    = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")
        private const val PREFS_NAME = "ble_prefs"
        private const val KEY_LAST_MAC = "last_obd_mac"
    }

    private val btManager = context.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager
    private val btAdapter: BluetoothAdapter? get() = btManager.adapter
    private val blePrefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    @Volatile private var gatt: BluetoothGatt? = null
    @Volatile private var writeChar: BluetoothGattCharacteristic? = null
    @Volatile private var negotiatedMtu: Int = 23
    @Volatile private var lastDeviceAddress: String? = blePrefs.getString(KEY_LAST_MAC, null)
    @Volatile var lastDisconnectStatus: Int = 0
        private set

    private val cmdMutex = Mutex()
    private val rxBuffer = StringBuilder()

    @Volatile private var connectDeferred: CompletableDeferred<Unit>? = null
    @Volatile private var writeAckDeferred: CompletableDeferred<Boolean>? = null
    @Volatile private var promptDeferred: CompletableDeferred<String>? = null

    private val _connectionState = MutableStateFlow("Disconnected")
    val connectionState: StateFlow<String> = _connectionState

    val isConnected: Boolean get() = gatt != null && writeChar != null

    suspend fun scanAndConnect(timeoutMs: Long = 10_000L) {
        val adapter = btAdapter ?: error("Bluetooth adapter unavailable")
        if (!adapter.isEnabled) error("Please turn on Bluetooth first")

        closeGattOnly()
        _connectionState.value = "Scanning for OBDLink CX..."

        val scanned = scanForObdLink(adapter, timeoutMs)
        val device = scanned ?: lastDeviceAddress
            ?.takeIf { BluetoothAdapter.checkBluetoothAddress(it) }
            ?.let { runCatching { adapter.getRemoteDevice(it) }.getOrNull() }
            ?: error("OBDLink CX not found! Unplug & replug CX to open 5-min pairing window.")

        connectGattAndAwaitReady(device, gattTimeoutMs = 12_000L)
    }

    /**
     * Fast mid-ride recovery: tries direct GATT reconnection by saved MAC address first
     * (works even after OBDLink CX closes its 5-minute pairing advertisement window),
     * falling back to a BLE scan if needed, then re-applies raw BMW CAN settings.
     */
    suspend fun reconnectAndInit(scanFallbackMs: Long = 6_000L): String {
        val adapter = btAdapter ?: error("Bluetooth adapter unavailable")
        if (!adapter.isEnabled) error("Bluetooth is turned off")

        closeGattOnly()

        var connected = false
        val savedMac = lastDeviceAddress?.takeIf { BluetoothAdapter.checkBluetoothAddress(it) }
        if (savedMac != null) {
            _connectionState.value = "Reconnecting ($savedMac)..."
            val directDev = runCatching { adapter.getRemoteDevice(savedMac) }.getOrNull()
            if (directDev != null) {
                connected = runCatching {
                    connectGattAndAwaitReady(directDev, gattTimeoutMs = 7_500L)
                }.isSuccess
            }
        }

        if (!connected) {
            closeGattOnly()
            _connectionState.value = "Rescanning for OBDLink CX..."
            val scanned = scanForObdLink(adapter, scanFallbackMs)
                ?: error("OBDLink CX unreachable")
            connectGattAndAwaitReady(scanned, gattTimeoutMs = 10_000L)
        }

        return initBmwRawCan()
    }

    private suspend fun scanForObdLink(adapter: BluetoothAdapter, timeoutMs: Long): BluetoothDevice? =
        withTimeoutOrNull(timeoutMs) {
            suspendCancellableCoroutine { cont ->
                val scanner = adapter.bluetoothLeScanner
                if (scanner == null) {
                    if (cont.isActive) cont.cancel(RuntimeException("BLE Scanner unavailable"))
                    return@suspendCancellableCoroutine
                }
                val callback = object : ScanCallback() {
                    override fun onScanResult(callbackType: Int, result: ScanResult) {
                        val name = result.device.name ?: result.scanRecord?.deviceName ?: ""
                        val hasUuid = result.scanRecord?.serviceUuids?.contains(ParcelUuid(SERVICE_UUID)) == true
                        if (name.contains("OBDLink", ignoreCase = true) || hasUuid) {
                            runCatching { scanner.stopScan(this) }
                            if (cont.isActive) cont.resume(result.device)
                        }
                    }
                    override fun onScanFailed(errorCode: Int) {
                        if (cont.isActive) cont.cancel(RuntimeException("BLE scan error: $errorCode"))
                    }
                }
                val settings = ScanSettings.Builder()
                    .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
                    .build()
                scanner.startScan(null, settings, callback)
                cont.invokeOnCancellation { runCatching { scanner.stopScan(callback) } }
            }
        }

    private suspend fun connectGattAndAwaitReady(device: BluetoothDevice, gattTimeoutMs: Long) {
        _connectionState.value = "Connecting GATT (${device.address})..."
        val ready = CompletableDeferred<Unit>()
        connectDeferred = ready
        negotiatedMtu = 23
        gatt = device.connectGatt(context, false, gattCallback, BluetoothDevice.TRANSPORT_LE)

        try {
            withTimeout(gattTimeoutMs) { ready.await() }
        } catch (e: Throwable) {
            closeGattOnly()
            throw e
        } finally {
            if (connectDeferred === ready) connectDeferred = null
        }

        lastDeviceAddress = device.address
        blePrefs.edit().putString(KEY_LAST_MAC, device.address).apply()
        _connectionState.value = "Connected (MTU $negotiatedMtu)"
    }

    private val gattCallback = object : BluetoothGattCallback() {
        override fun onConnectionStateChange(g: BluetoothGatt, status: Int, newState: Int) {
            if (gatt !== null && g !== gatt) {
                runCatching { g.close() }
                return
            }
            if (newState == BluetoothProfile.STATE_CONNECTED) {
                if (status == BluetoothGatt.GATT_SUCCESS) {
                    lastDisconnectStatus = 0
                    // Request low-latency connection interval (~11.25-15 ms) for faster UDS polling
                    // and stronger 2.4 GHz coexistence alongside CarPlay / Android Auto audio.
                    runCatching { g.requestConnectionPriority(BluetoothGatt.CONNECTION_PRIORITY_HIGH) }
                    if (!g.requestMtu(512)) {
                        g.discoverServices()
                    }
                } else {
                    lastDisconnectStatus = status
                    writeChar = null
                    connectDeferred?.completeExceptionally(RuntimeException("GATT connect failed (status $status)"))
                    runCatching { g.close() }
                    if (gatt === g) gatt = null
                    _connectionState.value = "Disconnected (GATT $status)"
                }
            } else if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                lastDisconnectStatus = status
                _connectionState.value = if (status == BluetoothGatt.GATT_SUCCESS) {
                    "Disconnected"
                } else {
                    "Disconnected (GATT $status)"
                }
                writeChar = null
                val dropErr = RuntimeException("BLE link dropped (GATT $status)")
                connectDeferred?.completeExceptionally(dropErr)
                writeAckDeferred?.completeExceptionally(dropErr)
                promptDeferred?.completeExceptionally(dropErr)
                runCatching { g.close() }
                if (gatt === g) gatt = null
            }
        }

        override fun onMtuChanged(g: BluetoothGatt, mtu: Int, status: Int) {
            if (g !== gatt) return
            negotiatedMtu = if (status == BluetoothGatt.GATT_SUCCESS) mtu else 23
            g.discoverServices()
        }

        override fun onServicesDiscovered(g: BluetoothGatt, status: Int) {
            if (g !== gatt) return
            if (status != BluetoothGatt.GATT_SUCCESS) {
                connectDeferred?.completeExceptionally(RuntimeException("Service discovery failed: $status"))
                return
            }
            val svc = g.getService(SERVICE_UUID)
            val notifyC = svc?.getCharacteristic(NOTIFY_UUID)
            val writeC = svc?.getCharacteristic(WRITE_UUID)
            if (notifyC == null || writeC == null) {
                connectDeferred?.completeExceptionally(RuntimeException("FFF0/FFF1/FFF2 missing"))
                return
            }
            writeChar = writeC
            g.setCharacteristicNotification(notifyC, true)

            val cccd = notifyC.getDescriptor(CCCD_UUID)
            if (cccd != null) {
                val ok = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    g.writeDescriptor(cccd, BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE) == BluetoothStatusCodes.SUCCESS
                } else {
                    @Suppress("DEPRECATION")
                    cccd.value = BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
                    @Suppress("DEPRECATION")
                    g.writeDescriptor(cccd)
                }
                if (!ok) {
                    connectDeferred?.completeExceptionally(RuntimeException("CCCD write initiation failed"))
                }
            } else {
                connectDeferred?.complete(Unit)
            }
        }

        override fun onDescriptorWrite(g: BluetoothGatt, descriptor: BluetoothGattDescriptor, status: Int) {
            if (g !== gatt) return
            if (descriptor.uuid == CCCD_UUID) {
                if (status == BluetoothGatt.GATT_SUCCESS) connectDeferred?.complete(Unit)
                else connectDeferred?.completeExceptionally(RuntimeException("CCCD failed ($status)"))
            }
        }

        override fun onCharacteristicWrite(g: BluetoothGatt, characteristic: BluetoothGattCharacteristic, status: Int) {
            if (g !== gatt) return
            writeAckDeferred?.complete(status == BluetoothGatt.GATT_SUCCESS)
        }

        override fun onCharacteristicChanged(g: BluetoothGatt, characteristic: BluetoothGattCharacteristic, value: ByteArray) {
            if (g !== gatt) return
            handleIncomingBytes(value)
        }

        @Deprecated("Deprecated in API 33")
        override fun onCharacteristicChanged(g: BluetoothGatt, characteristic: BluetoothGattCharacteristic) {
            if (g !== gatt) return
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
                @Suppress("DEPRECATION")
                handleIncomingBytes(characteristic.value ?: return)
            }
        }
    }

    private fun handleIncomingBytes(bytes: ByteArray) {
        val chunk = bytes.toString(Charsets.US_ASCII)
        synchronized(rxBuffer) {
            rxBuffer.append(chunk)
            if (rxBuffer.contains(">")) {
                promptDeferred?.complete(rxBuffer.toString())
            }
        }
    }

    private suspend fun writeBytesLocked(g: BluetoothGatt, wc: BluetoothGattCharacteristic, payload: ByteArray) {
        val maxChunk = maxOf(20, negotiatedMtu - 3)
        var offset = 0
        while (offset < payload.size) {
            val end = minOf(offset + maxChunk, payload.size)
            val slice = payload.copyOfRange(offset, end)
            val wAck = CompletableDeferred<Boolean>()
            writeAckDeferred = wAck
            try {
                val ok = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    g.writeCharacteristic(wc, slice, BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT) == BluetoothStatusCodes.SUCCESS
                } else {
                    @Suppress("DEPRECATION")
                    wc.writeType = BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT
                    @Suppress("DEPRECATION")
                    wc.value = slice
                    @Suppress("DEPRECATION")
                    g.writeCharacteristic(wc)
                }
                if (!ok) error("BLE write rejected")
                val ackSuccess = withTimeout(2500L) { wAck.await() }
                if (!ackSuccess) error("BLE GATT characteristic write failed")
            } finally {
                if (writeAckDeferred === wAck) writeAckDeferred = null
            }
            offset = end
        }
    }

    suspend fun cmd(command: String, timeoutMs: Long = 1500L): String = cmdMutex.withLock {
        val g = gatt ?: error("Not connected")
        val wc = writeChar ?: error("Write characteristic unavailable")

        synchronized(rxBuffer) { rxBuffer.clear() }
        val pDef = CompletableDeferred<String>()
        promptDeferred = pDef

        val raw = try {
            val payload = (command.trim() + "\r").toByteArray(Charsets.US_ASCII)
            writeBytesLocked(g, wc, payload)

            val awaited = withTimeoutOrNull(timeoutMs) { pDef.await() }
            if (awaited != null) {
                awaited
            } else {
                val partial = synchronized(rxBuffer) { rxBuffer.toString() }
                // If STN2310 timed out mid-listen without emitting '>', nudge it back to prompt
                // so the next command cannot collide or parse a late response.
                if (!partial.contains(">") && isConnected) {
                    val recoverDef = CompletableDeferred<String>()
                    promptDeferred = recoverDef
                    runCatching {
                        writeBytesLocked(g, wc, "\r".toByteArray(Charsets.US_ASCII))
                        withTimeoutOrNull(300L) { recoverDef.await() }
                    }
                    synchronized(rxBuffer) { rxBuffer.clear() }
                }
                partial
            }
        } finally {
            promptDeferred = null
            writeAckDeferred = null
        }

        raw.replace("\r", "\n")
            .lineSequence()
            .map { it.trim() }
            .filter { it.isNotEmpty() && it != command.trim() && it != ">" }
            .joinToString("\n")
    }

    suspend fun initBmwRawCan(): String {
        cmd("ATD", 2000L)
        cmd("ATE0")
        cmd("ATSH6F1")
        cmd("ATCF600")
        cmd("ATCM700")
        cmd("ATPBC001")
        cmd("ATSPB")
        cmd("ATAT0")
        cmd("ATST32")
        cmd("ATAL")
        cmd("ATH1")
        cmd("ATS0")
        cmd("ATL0")
        cmd("ATCSM0")
        cmd("ATJE")
        cmd("ATCAF0")
        return cmd("STI")
    }

    /**
     * Reads 12V OBD pin-16 supply voltage directly from the OBDLink CX ADC via `ATRV`
     * without disturbing the active `ATSPB` / `0x6F1` raw CAN configuration.
     */
    suspend fun readBatteryVoltage(): Float {
        val raw = runCatching { cmd("ATRV", 600L) }.getOrNull() ?: return Float.NaN
        val m = Regex("([0-9]+(?:[.,][0-9]+)?)").find(raw) ?: return Float.NaN
        return m.groupValues[1].replace(',', '.').toFloatOrNull() ?: Float.NaN
    }

    suspend fun bmwUdsRequest(udsHex: String, ecuAddr: Int = 0x78): ByteArray? {
        val cleanUds = udsHex.uppercase().replace(Regex("[^0-9A-F]"), "")
        if (cleanUds.length % 2 != 0) return null
        val byteLen = cleanUds.length / 2
        if (byteLen !in 1..6) return null

        val reqBytes = cleanUds.chunked(2).map { it.toInt(16).toByte() }.toByteArray()
        val reqSid = reqBytes[0].toInt() and 0xFF

        val tgt = "%02X".format(ecuAddr)
        val rxPrefix = "%03XF1".format(0x600 + ecuAddr)
        val sfFrame = ("$tgt%02X$cleanUds".format(byteLen)).padEnd(16, '0')

        var lines = parseHexLines(cmd(sfFrame, 1200L), rxPrefix)
        if (lines.isEmpty()) return null

        // NRC 0x78 (responsePending): the ECU is still working and will send the real reply later
        // (up to P2* = 5 s). The adapter only listens for replies right after it sends something, so
        // keep the listen window open with silent TesterPresent (3E 80 = no positive response).
        var pendingPolls = 0
        while (true) {
            val idx = lines.indexOfFirst { !isResponsePending(it, reqSid) }
            if (idx >= 0) {
                lines = lines.subList(idx, lines.size)
                break
            }
            if (++pendingPolls > 25) return null
            lines = parseHexLines(cmd("${tgt}023E800000000000", 1200L), rxPrefix)
        }

        val firstPayload = lines[0]
        if (firstPayload.isEmpty()) return null
        val pciType = (firstPayload[0].toInt() ushr 4) and 0x0F

        if (pciType == 0x0) {
            val len = firstPayload[0].toInt() and 0x0F
            if (len < 1 || firstPayload.size < 1 + len) return null
            val udsResp = firstPayload.copyOfRange(1, 1 + len)
            return if (matchesPositiveUdsHeader(udsResp, reqBytes)) udsResp else null
        }

        if (pciType == 0x1) {
            if (firstPayload.size < 3) return null
            val totalLen = ((firstPayload[0].toInt() and 0x0F) shl 8) or (firstPayload[1].toInt() and 0xFF)
            if (totalLen <= 6) return null

            val data = ArrayList<Byte>(totalLen)
            for (i in 2 until firstPayload.size) {
                if (data.size < totalLen) data.add(firstPayload[i])
            }

            // Abort early if the First Frame header doesn't match the requested service + DID/Routine.
            if (!matchesPositiveUdsHeaderPrefix(data, reqBytes)) return null

            // ISO-TP Flow Control: 8-byte padded frame (DLC=8), CTS (0x30), BS=0 (stream all CFs
            // without pausing for intermediate FC frames over BLE), STmin=1 ms (0x01).
            val fcFrame = ("${tgt}300001").padEnd(16, '0')
            var expectedSeq = 1
            var fcAttempts = 0
            while (data.size < totalLen && fcAttempts < 4) {
                fcAttempts++
                val fcRaw = cmd(fcFrame, 1200L)
                val cfList = parseHexLines(fcRaw, rxPrefix)
                if (cfList.isEmpty()) break
                for (cf in cfList) {
                    if (cf.isNotEmpty() && ((cf[0].toInt() ushr 4) and 0x0F) == 0x2) {
                        val seq = cf[0].toInt() and 0x0F
                        if (seq != expectedSeq) {
                            // Dropped or out-of-order Consecutive Frame -> reject to prevent byte shifts!
                            return null
                        }
                        expectedSeq = (expectedSeq + 1) and 0x0F
                        for (i in 1 until cf.size) {
                            if (data.size < totalLen) data.add(cf[i])
                        }
                    }
                }
            }
            if (data.size != totalLen) return null
            val udsResp = data.toByteArray()
            return if (matchesPositiveUdsHeader(udsResp, reqBytes)) udsResp else null
        }
        return null
    }

    /**
     * Verifies that [resp] is a positive UDS response (`reqSid + 0x40`) whose echoed identifier
     * matches [reqBytes] (DID bytes for Service 0x22, SubFunction + RoutineID for Service 0x31).
     */
    private fun matchesPositiveUdsHeader(resp: ByteArray, reqBytes: ByteArray): Boolean {
        if (resp.isEmpty()) return false
        val reqSid = reqBytes[0].toInt() and 0xFF
        val expectedRespSid = (reqSid + 0x40) and 0xFF
        if ((resp[0].toInt() and 0xFF) != expectedRespSid) return false
        return when (reqSid) {
            0x22 -> reqBytes.size >= 3 && resp.size >= 3 &&
                resp[1] == reqBytes[1] && resp[2] == reqBytes[2]
            0x31 -> reqBytes.size >= 4 && resp.size >= 4 &&
                resp[1] == reqBytes[1] && resp[2] == reqBytes[2] && resp[3] == reqBytes[3]
            else -> true
        }
    }

    private fun matchesPositiveUdsHeaderPrefix(partial: List<Byte>, reqBytes: ByteArray): Boolean {
        if (partial.isEmpty()) return false
        val reqSid = reqBytes[0].toInt() and 0xFF
        val expectedRespSid = (reqSid + 0x40) and 0xFF
        if ((partial[0].toInt() and 0xFF) != expectedRespSid) return false
        val idLen = when (reqSid) {
            0x22 -> minOf(3, partial.size, reqBytes.size)
            0x31 -> minOf(4, partial.size, reqBytes.size)
            else -> 1
        }
        for (i in 1 until idLen) {
            if (partial[i] != reqBytes[i]) return false
        }
        return true
    }

    /** Single frame `03 7F <sid> 78` = negative response "requestCorrectlyReceived-ResponsePending". */
    private fun isResponsePending(frame: ByteArray, reqSid: Int): Boolean =
        frame.size >= 4 &&
            (frame[0].toInt() and 0xFF) == 0x03 &&
            (frame[1].toInt() and 0xFF) == 0x7F &&
            (frame[2].toInt() and 0xFF) == reqSid &&
            (frame[3].toInt() and 0xFF) == 0x78

    private fun parseHexLines(raw: String, prefix: String): List<ByteArray> {
        val out = mutableListOf<ByteArray>()
        for (line in raw.uppercase().lineSequence()) {
            val clean = line.replace(Regex("[^0-9A-F]"), "")
            if (clean.startsWith(prefix) && clean.length >= prefix.length + 2) {
                val body = clean.substring(prefix.length)
                if (body.length % 2 == 0) {
                    out.add(body.chunked(2).map { it.toInt(16).toByte() }.toByteArray())
                }
            }
        }
        return out
    }

    private fun closeGattOnly() {
        val old = gatt
        gatt = null
        writeChar = null
        runCatching { old?.disconnect() }
        runCatching { old?.close() }
    }

    fun disconnect() {
        closeGattOnly()
        _connectionState.value = "Disconnected"
    }
}
