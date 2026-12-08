package si.kalin.ihkalogger

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.SystemClock
import androidx.core.content.ContextCompat
import java.util.concurrent.atomic.AtomicReference

data class GpsFix(
    val lat: Double,
    val lon: Double,
    val altM: Double?,
    val speedKmh: Float?,
    val bearingDeg: Float?,
    val accuracyM: Float?
)

/**
 * Lightweight 1 Hz GNSS / Fused location tracker using platform [LocationManager] (API 31+).
 * Only runs while active; automatically expires stale fixes (>15 s) so tunnels don't freeze coordinates.
 */
class GpsTracker(private val context: Context) {

    private val locationManager = context.getSystemService(Context.LOCATION_SERVICE) as LocationManager
    private val latestLocation = AtomicReference<Location?>(null)

    @Volatile
    var isTracking: Boolean = false
        private set

    private val listener = LocationListener { loc ->
        val prev = latestLocation.get()
        if (shouldAccept(prev, loc)) {
            latestLocation.set(loc)
        }
    }

    fun hasLocationPermission(): Boolean =
        hasFinePermission() ||
            ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_COARSE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED

    private fun hasFinePermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED

    @SuppressLint("MissingPermission")
    fun start(): Boolean {
        if (!hasLocationPermission()) {
            stop()
            return false
        }
        if (isTracking) return true

        val executor = ContextCompat.getMainExecutor(context)
        val providers = buildList {
            if (hasFinePermission() && runCatching { locationManager.allProviders.contains(LocationManager.GPS_PROVIDER) }.getOrDefault(false)) {
                add(LocationManager.GPS_PROVIDER)
            }
            if (runCatching { locationManager.allProviders.contains(LocationManager.FUSED_PROVIDER) }.getOrDefault(false)) {
                add(LocationManager.FUSED_PROVIDER)
            }
            if (isEmpty() && runCatching { locationManager.allProviders.contains(LocationManager.NETWORK_PROVIDER) }.getOrDefault(false)) {
                add(LocationManager.NETWORK_PROVIDER)
            }
        }

        if (providers.isEmpty()) return false

        // Seed only if a very recent fix (<= 15 s old) is already available.
        var bestSeed: Location? = null
        for (p in providers) {
            val last = runCatching { locationManager.getLastKnownLocation(p) }.getOrNull() ?: continue
            if (fixAgeMs(last) <= MAX_FIX_AGE_MS && shouldAccept(bestSeed, last)) {
                bestSeed = last
            }
        }
        latestLocation.set(bestSeed)

        var registeredAny = false
        for (p in providers) {
            val ok = runCatching {
                locationManager.requestLocationUpdates(p, 500L, 0f, executor, listener)
            }.isSuccess
            if (ok) registeredAny = true
        }
        isTracking = registeredAny
        return registeredAny
    }

    fun stop() {
        if (isTracking) {
            runCatching { locationManager.removeUpdates(listener) }
        }
        isTracking = false
        latestLocation.set(null)
    }

    /** Returns the latest fix if fresher than [maxAgeMs], or null if unavailable / stale (e.g. inside a tunnel). */
    fun currentFix(maxAgeMs: Long = MAX_FIX_AGE_MS): GpsFix? {
        if (!hasLocationPermission()) return null
        val loc = latestLocation.get() ?: return null
        if (fixAgeMs(loc) > maxAgeMs) return null
        return GpsFix(
            lat = loc.latitude,
            lon = loc.longitude,
            altM = if (loc.hasAltitude()) loc.altitude else null,
            speedKmh = if (loc.hasSpeed()) loc.speed * 3.6f else null,
            bearingDeg = if (loc.hasBearing()) loc.bearing else null,
            accuracyM = if (loc.hasAccuracy()) loc.accuracy else null
        )
    }

    private fun shouldAccept(prev: Location?, candidate: Location): Boolean {
        if (prev == null) return true
        val dtMs = (candidate.elapsedRealtimeNanos - prev.elapsedRealtimeNanos) / 1_000_000L
        if (dtMs > 3_500L) return true
        if (dtMs < -1_000L) return false
        // Within the same ~3.5 s window, prefer true satellite GPS or tighter horizontal accuracy.
        val candIsGps = candidate.provider == LocationManager.GPS_PROVIDER
        val prevIsGps = prev.provider == LocationManager.GPS_PROVIDER
        if (candIsGps && !prevIsGps) return true
        val candAcc = if (candidate.hasAccuracy()) candidate.accuracy else Float.MAX_VALUE
        val prevAcc = if (prev.hasAccuracy()) prev.accuracy else Float.MAX_VALUE
        return candAcc <= prevAcc + 5f
    }

    private fun fixAgeMs(loc: Location): Long =
        ((SystemClock.elapsedRealtimeNanos() - loc.elapsedRealtimeNanos) / 1_000_000L).coerceAtLeast(0L)

    companion object {
        private const val MAX_FIX_AGE_MS = 15_000L
    }
}
