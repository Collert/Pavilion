package ca.pavilion.pos

import android.app.Application
import ca.pavilion.pos.pay.SquareProvider

/** Starts Square's SDK as early as possible (Square recommends Application.onCreate). */
class PavilionApp : Application() {

    lateinit var square: SquareProvider
        private set

    override fun onCreate() {
        super.onCreate()
        square = SquareProvider(this, Prefs(this))
        square.initializeFromSavedId()
    }
}
