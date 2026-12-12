package dev.sunmoo.dgen1companion

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

class StatusReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_STATUS) return
        val state = intent.getStringExtra("state") ?: "idle"
        val title = intent.getStringExtra("title") ?: ""
        val subtitle = intent.getStringExtra("subtitle") ?: ""

        val pending = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            try {
                val res = StatusController.applyState(context, state, title, subtitle)
                Log.i("Dgen1Companion", "Broadcast applied: $res")
            } catch (e: Exception) {
                Log.e("Dgen1Companion", "Broadcast failed", e)
            } finally {
                pending.finish()
            }
        }
    }

    companion object {
        const val ACTION_STATUS = "dev.sunmoo.dgen1companion.ACTION_STATUS"
    }
}
