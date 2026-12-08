package ca.pavilion.pos.pay

import com.squareup.sdk.mobilepayments.MobilePaymentsSdk
import com.squareup.sdk.mobilepayments.mockreader.ui.MockReaderUI

/** Debug builds: Square's simulated reader, for test payments in the sandbox (real readers and Tap to Pay can't be used there). */
object MockReader {
    fun showIfSandbox() {
        if (MobilePaymentsSdk.isSandboxEnvironment()) MockReaderUI.show()
    }

    fun hide() = MockReaderUI.hide()
}
