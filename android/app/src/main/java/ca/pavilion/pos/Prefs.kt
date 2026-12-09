package ca.pavilion.pos

import android.content.Context

/** What the app remembers between launches. No secrets: Square's token is fetched each launch and kept in memory. */
class Prefs(context: Context) {
    private val prefs = context.getSharedPreferences("pavilion-pos", Context.MODE_PRIVATE)

    /** The Pavilion server's origin (https://host[:port]), or null before setup. */
    var serverOrigin: String?
        get() = prefs.getString("server_origin", null)
        set(value) = prefs.edit().putString("server_origin", value).apply()

    /** The Square application id the server gave last: the SDK is initialized with it when the app starts. */
    var squareApplicationId: String?
        get() = prefs.getString("square_application_id", null)
        set(value) {
            prefs.edit().putString("square_application_id", value).commit()  // before a restart, so written now
        }

    /** Whether the permissions explanation was shown once already. */
    var permissionsExplained: Boolean
        get() = prefs.getBoolean("permissions_explained", false)
        set(value) = prefs.edit().putBoolean("permissions_explained", value).apply()
}
