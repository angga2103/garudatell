package com.garudatel.ipay.mobile_flutter

import android.app.Activity
import android.content.Intent
import android.media.AudioManager
import android.media.ToneGenerator
import android.os.Build
import android.os.Bundle
import android.provider.ContactsContract
import android.view.View
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    private var toneGenerator: ToneGenerator? = null
    private var pendingContactResult: MethodChannel.Result? = null
    private var deepLinkChannel: MethodChannel? = null
    private var initialDeepLink: String? = null
    private val CONTACT_PICKER_REQUEST_CODE = 9042

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        initialDeepLink = extractDeepLink(intent)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            window.decorView.importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS
        }
        try {
            toneGenerator = ToneGenerator(AudioManager.STREAM_MUSIC, 100)
        } catch (e: Exception) {
            e.printStackTrace()
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        val link = extractDeepLink(intent)
        if (!link.isNullOrEmpty()) {
            initialDeepLink = link
            deepLinkChannel?.invokeMethod("onDeepLink", link)
        }
    }

    private fun extractDeepLink(intent: Intent?): String? {
        if (intent?.action != Intent.ACTION_VIEW) return null
        return intent.dataString
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "com.garudatel.ipay/scanner_feedback")
            .setMethodCallHandler { call, result ->
                when (call.method) {
                    "playBeep" -> {
                        try {
                            if (toneGenerator == null) {
                                toneGenerator = ToneGenerator(AudioManager.STREAM_MUSIC, 100)
                            }
                            // Nada bip standar scanner kasir minimarket / retail
                            toneGenerator?.startTone(ToneGenerator.TONE_PROP_BEEP, 120)
                            result.success(true)
                        } catch (e: Exception) {
                            e.printStackTrace()
                            result.success(false)
                        }
                    }
                    "playErrorBeep" -> {
                        try {
                            if (toneGenerator == null) {
                                toneGenerator = ToneGenerator(AudioManager.STREAM_MUSIC, 100)
                            }
                            toneGenerator?.startTone(ToneGenerator.TONE_PROP_BEEP2, 180)
                            result.success(true)
                        } catch (e: Exception) {
                            e.printStackTrace()
                            result.success(false)
                        }
                    }
                    else -> result.notImplemented()
                }
            }

        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "com.garudatel.ipay/contact_picker")
            .setMethodCallHandler { call, result ->
                if (call.method == "pickContact") {
                    try {
                        pendingContactResult?.success(mapOf("status" to "cancelled"))
                        pendingContactResult = result
                        val intent = Intent(Intent.ACTION_PICK, ContactsContract.CommonDataKinds.Phone.CONTENT_URI)
                        startActivityForResult(intent, CONTACT_PICKER_REQUEST_CODE)
                    } catch (e: Exception) {
                        pendingContactResult = null
                        result.success(
                            mapOf(
                                "status" to "error",
                                "message" to (e.message ?: "Gagal membuka daftar kontak HP")
                            )
                        )
                    }
                } else {
                    result.notImplemented()
                }
            }

        deepLinkChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, "com.garudatel.ipay/deep_link")
        deepLinkChannel?.setMethodCallHandler { call, result ->
            if (call.method == "getInitialLink") {
                val link = initialDeepLink
                initialDeepLink = null
                result.success(link)
            } else {
                result.notImplemented()
            }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == CONTACT_PICKER_REQUEST_CODE) {
            val callback = pendingContactResult
            pendingContactResult = null
            if (resultCode == Activity.RESULT_OK && data?.data != null) {
                try {
                    val contactUri = data.data!!
                    val projection = arrayOf(
                        ContactsContract.CommonDataKinds.Phone.NUMBER,
                        ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME
                    )
                    var phone = ""
                    var name = ""
                    contentResolver.query(contactUri, projection, null, null, null)?.use { cursor ->
                        if (cursor.moveToFirst()) {
                            val numIdx = cursor.getColumnIndex(ContactsContract.CommonDataKinds.Phone.NUMBER)
                            val nameIdx = cursor.getColumnIndex(ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME)
                            if (numIdx >= 0) phone = cursor.getString(numIdx) ?: ""
                            if (nameIdx >= 0) name = cursor.getString(nameIdx) ?: ""
                        }
                    }
                    if (phone.isNotEmpty()) {
                        callback?.success(
                            mapOf(
                                "status" to "ok",
                                "phone" to phone,
                                "name" to name
                            )
                        )
                    } else {
                        callback?.success(
                            mapOf(
                                "status" to "error",
                                "message" to "Kontak yang dipilih tidak memiliki nomor telepon."
                            )
                        )
                    }
                } catch (e: Exception) {
                    callback?.success(
                        mapOf(
                            "status" to "error",
                            "message" to (e.message ?: "Gagal membaca nomor kontak terpilih")
                        )
                    )
                }
            } else {
                callback?.success(mapOf("status" to "cancelled"))
            }
            return
        }
        super.onActivityResult(requestCode, resultCode, data)
    }

    override fun onDestroy() {
        toneGenerator?.release()
        toneGenerator = null
        pendingContactResult = null
        super.onDestroy()
    }
}
