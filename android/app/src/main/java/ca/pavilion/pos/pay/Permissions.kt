package ca.pavilion.pos.pay

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.content.ContextCompat

/** The runtime permissions Square's Mobile Payments SDK asks apps to request. */
object Permissions {
    val required: List<String> = buildList {
        add(Manifest.permission.ACCESS_FINE_LOCATION)   // Square checks payments happen where the store is
        add(Manifest.permission.ACCESS_COARSE_LOCATION)
        add(Manifest.permission.READ_PHONE_STATE)       // identifies the device to Square
        add(Manifest.permission.RECORD_AUDIO)           // Square's magstripe readers (and Pavilion's Talk button)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            add(Manifest.permission.BLUETOOTH_CONNECT)  // Square's Bluetooth readers
            add(Manifest.permission.BLUETOOTH_SCAN)
        }
    }

    fun missing(context: Context): List<String> =
        required.filter { ContextCompat.checkSelfPermission(context, it) != PackageManager.PERMISSION_GRANTED }
}
