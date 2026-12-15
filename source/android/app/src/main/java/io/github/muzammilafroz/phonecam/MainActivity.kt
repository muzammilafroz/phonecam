package io.github.muzammilafroz.phonecam

import android.app.Activity
import android.os.Bundle
import io.github.muzammilafroz.phonecam.core.PROTOCOL_VERSION

class MainActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        title = "PhoneCam $PROTOCOL_VERSION"
    }
}
