package com.costguard.android

import android.app.Application
import com.costguard.android.data.api.ApiClient

class CostGuardApp : Application() {
    override fun onCreate() {
        super.onCreate()
        // Restore the saved server URL and credentials before any screen makes a request.
        ApiClient.init(this)
    }
}
