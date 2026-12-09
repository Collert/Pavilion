package ca.pavilion.pos.pay

/** Release builds don't include Square's simulated reader (Square: "do not ship in release builds"). */
object MockReader {
    fun showIfSandbox() = Unit
    fun hide() = Unit
}
