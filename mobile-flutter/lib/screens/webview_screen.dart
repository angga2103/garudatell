import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:flutter/material.dart';
import 'package:path_provider/path_provider.dart';
import 'package:share_plus/share_plus.dart';
import 'package:flutter/services.dart';
import 'package:printing/printing.dart';
import 'package:url_launcher/url_launcher.dart';
import 'package:webview_flutter/webview_flutter.dart';
import 'package:webview_flutter_android/webview_flutter_android.dart';
import '../config/app_config.dart';
import '../services/app_update_service.dart';
import '../services/fcm_service.dart';
import '../services/printer_service.dart';
import '../services/storage_service.dart';
import 'pos/pos_main_screen.dart';
import 'printer_settings_screen.dart';

class WebViewScreen extends StatefulWidget {
  const WebViewScreen({super.key});

  @override
  State<WebViewScreen> createState() => _WebViewScreenState();
}

class _WebViewScreenState extends State<WebViewScreen> {
  static const MethodChannel _contactPickerChannel = MethodChannel('com.garudatel.ipay/contact_picker');
  static const MethodChannel _deepLinkChannel = MethodChannel('com.garudatel.ipay/deep_link');
  late final WebViewController _controller;
  int _loadingProgress = 0;
  bool _hasError = false;
  String _errorMessage = '';
  bool _hasCheckedInitialUpdate = false;
  StreamSubscription<NotificationTapAction>? _notifTapSub;
  StreamSubscription<String>? _fcmTokenSub;

  @override
  void initState() {
    super.initState();
    _initWebView();
    _initNotificationTapListener();
    _initDeepLinkListener();
    // Minta izin notifikasi Android 13+ dengan aman SETELAH UI pertama selesai dirender
    WidgetsBinding.instance.addPostFrameCallback((_) {
      Future.delayed(const Duration(milliseconds: 1200), () {
        if (mounted) {
          FcmService.instance.requestNotificationPermissionAfterUiReady();
        }
      });
    });
  }

  String? _resolveDeepLinkUrl(String? rawLink) {
    final raw = (rawLink ?? '').trim();
    if (raw.isEmpty) return null;
    if (raw.startsWith('https://ipay.my.id') || raw.startsWith('http://ipay.my.id')) {
      final parsed = Uri.tryParse(raw);
      if (parsed != null && parsed.host == 'ipay.my.id') {
        return parsed.replace(scheme: 'https').toString();
      }
      return null;
    }
    if (raw.startsWith('ipay://')) {
      final uri = Uri.tryParse(raw);
      if (uri == null) return null;
      final qPath = (uri.queryParameters['path'] ?? '').trim();
      if (qPath.isNotEmpty) {
        if (qPath.contains('://') || qPath.startsWith('//') || qPath.contains('\\')) {
          return null;
        }
        final cleanPath = qPath.startsWith('/') ? qPath : '/$qPath';
        return '${AppConfig.baseUrl}$cleanPath';
      }
      if (uri.path.isNotEmpty && uri.path != '/') {
        if (uri.path.startsWith('//') || uri.path.contains('\\')) return null;
        final q = uri.hasQuery ? '?${uri.query}' : '';
        return '${AppConfig.baseUrl}${uri.path}$q';
      }
    }
    return null;
  }

  Future<void> _initDeepLinkListener() async {
    _deepLinkChannel.setMethodCallHandler((call) async {
      if (call.method == 'onDeepLink') {
        final url = _resolveDeepLinkUrl(call.arguments?.toString());
        if (url != null && mounted) {
          debugPrint('[DeepLink] Navigating live to: $url');
          await _controller.loadRequest(Uri.parse(url));
        }
      }
    });

    try {
      final initialRaw = await _deepLinkChannel.invokeMethod<String>('getInitialLink');
      final url = _resolveDeepLinkUrl(initialRaw);
      if (url != null && mounted) {
        debugPrint('[DeepLink] Navigating initial link to: $url');
        await _controller.loadRequest(Uri.parse(url));
      }
    } catch (e) {
      debugPrint('[DeepLink] Initial link check skipped: $e');
    }
  }

  void _initNotificationTapListener() {
    _notifTapSub = FcmService.instance.onNotificationTap.listen((action) {
      if (!mounted) return;
      _handleNotificationTapAction(action);
    });
    // Begitu token FCM baru tiba/refresh, langsung suntikkan ke WebView agar langsung terikat dengan akun login
    _fcmTokenSub = FcmService.instance.onTokenReady.listen((_) {
      if (!mounted) return;
      FcmService.instance.injectTokenToWeb(_controller);
    });
  }

  Future<void> _handleNotificationTapAction(NotificationTapAction tap) async {
    if (!mounted) return;
    debugPrint('[WebView] Handling notification tap: action=${tap.action}, link=${tap.link}');

    if (tap.action == 'app_update' || tap.link.toLowerCase().contains('/download/apk')) {
      final found = await AppUpdateService().checkForUpdate(context, silent: false);
      if (!found && mounted) {
        final dlUri = Uri.parse('${AppConfig.baseUrl}/download/apk');
        if (await canLaunchUrl(dlUri)) {
          await launchUrl(dlUri, mode: LaunchMode.externalApplication);
        }
      }
      return;
    }

    final link = tap.link.trim();
    if (link.isEmpty || link == '/') {
      await _controller.loadRequest(Uri.parse(AppConfig.webUrl));
      return;
    }

    if (link.startsWith('http://') || link.startsWith('https://')) {
      final parsed = Uri.tryParse(link);
      if (parsed != null && (parsed.host == 'ipay.my.id' || parsed.host == 'www.ipay.my.id')) {
        await _controller.loadRequest(parsed.replace(scheme: 'https'));
      } else if (parsed != null) {
        if (await canLaunchUrl(parsed)) {
          await launchUrl(parsed, mode: LaunchMode.externalApplication);
        }
      }
      return;
    }

    final targetPath = link.startsWith('/') ? link : '/$link';
    await _controller.loadRequest(Uri.parse('${AppConfig.baseUrl}$targetPath'));
  }

  @override
  void dispose() {
    _notifTapSub?.cancel();
    _fcmTokenSub?.cancel();
    super.dispose();
  }

  void _initWebView() {
    _hasError = false;

    final WebViewController controller = WebViewController();

    controller
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setBackgroundColor(const Color(0xFFF5F8FA))
      ..setUserAgent("Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36 IPAY_NATIVE_APP/1.0")
      ..setNavigationDelegate(
        NavigationDelegate(
          onProgress: (int progress) {
            setState(() {
              _loadingProgress = progress;
            });
          },
          onPageStarted: (String url) {
            setState(() {
              _hasError = false;
            });
            controller.runJavaScript("""
              window.isIpayNative = true;
              window.isIpayNativeApp = true;
              window.isGarudaTelNativeApp = true;
              window.hasNativeContactPicker = true;
              window.openNativeContactPicker = function(callbackId) {
                if (window.PrintChannel) {
                  window.PrintChannel.postMessage(JSON.stringify({
                    type: 'pick_contact',
                    action: 'pick_contact',
                    callback_id: callbackId || ''
                  }));
                }
              };
            """);
          },
          onNavigationRequest: (NavigationRequest request) {
            final url = request.url;
            debugPrint('[WebView Navigation] Requested URL: $url');

            // 1. CEGAT URL CETAK RAWBT THERMAL DARI WEB
            if (url.startsWith('rawbt:')) {
              _handleRawBtUrl(url);
              return NavigationDecision.prevent;
            }

            // 2. CEGAT URL WHATSAPP (whatsapp://, wa.me, api.whatsapp.com)
            if (url.startsWith('whatsapp:') ||
                url.contains('wa.me/') ||
                url.contains('api.whatsapp.com/')) {
              _handleWhatsAppUrl(url);
              return NavigationDecision.prevent;
            }

            // 3. CEGAT PROTOKOL TELEPON, SMS, DAN EMAIL
            if (url.startsWith('tel:') || url.startsWith('sms:') || url.startsWith('mailto:')) {
              _handleIntentUrl(url);
              return NavigationDecision.prevent;
            }

            // 4. CEGAT URL KASIR POS UNTUK MEMBUKA POS OFFLINE NATIVE
            if (url.contains('/pos') || url.contains('launch_web_pos')) {
              Navigator.push(
                context,
                MaterialPageRoute(builder: (_) => const PosMainScreen()),
              );
              return NavigationDecision.prevent;
            }

            // 5. CEGAT UNDUHAN INSTALLER APK -> BUKA VIA DOWNLOAD MANAGER / BROWSER EKSTERNAL
            if (url.contains('/download/apk') ||
                url.contains('/download/app') ||
                url.toLowerCase().endsWith('.apk')) {
              _handleExternalDownloadUrl(url);
              return NavigationDecision.prevent;
            }

            // 6. CEGAT UNDUHAN PDF (REKENING KORAN, SOP PAKET DATA, FILE .PDF) -> IN-APP NATIVE PDF ACTION
            if (url.contains('/mutasi/download-pdf') ||
                url.contains('/mutasi/rekening-koran') ||
                url.contains('/rekening-koran') ||
                url.contains('/download/sop-paket-data') ||
                url.toLowerCase().contains('.pdf') ||
                url.contains('raw=1') ||
                url.contains('format=pdf')) {
              _downloadPdfViaWebView(url);
              return NavigationDecision.prevent;
            }

            // 7. CEGAT UNDUHAN PUBLIK LAINNYA (/download/)
            if (url.contains('/download/')) {
              _handleExternalDownloadUrl(url);
              return NavigationDecision.prevent;
            }

            return NavigationDecision.navigate;
          },
          onPageFinished: (String url) async {
            // Suntikkan flag & polyfill pencetakan serta CSS pembersih native
            await controller.runJavaScript("""
              (function() {
                window.isIpayNative = true;
                window.isIpayNativeApp = true;
                window.isGarudaTelNativeApp = true;
                window.hasNativeContactPicker = true;
                window.appVersion = '${AppConfig.appVersion}';

                // Polyfill global openNativeContactPicker (Buku Kontak HP Native Android)
                window.openNativeContactPicker = function(callbackId) {
                  if (window.PrintChannel) {
                    window.PrintChannel.postMessage(JSON.stringify({
                      type: 'pick_contact',
                      action: 'pick_contact',
                      callback_id: callbackId || ''
                    }));
                  }
                };
                
                // Polyfill global openPrinterSettings
                window.openPrinterSettings = function() {
                  if (window.PrintChannel) {
                    window.PrintChannel.postMessage(JSON.stringify({ type: 'open_settings' }));
                  }
                };

                // Polyfill global openPosScreen (Kasir Offline Native)
                window.openPosScreen = function() {
                  if (window.PrintChannel) {
                    window.PrintChannel.postMessage(JSON.stringify({ type: 'open_pos', action: 'open_pos' }));
                  }
                };

                // Polyfill global checkAppUpdate
                window.checkAppUpdate = function() {
                  if (window.PrintChannel) {
                    window.PrintChannel.postMessage(JSON.stringify({ type: 'check_update', action: 'check_update' }));
                  }
                };

                // Polyfill global showWhatsNew
                window.showWhatsNew = function() {
                  if (window.PrintChannel) {
                    window.PrintChannel.postMessage(JSON.stringify({ type: 'whats_new', action: 'whats_new' }));
                  }
                };

                // 1. Injeksi CSS Khusus Native
                if (!document.getElementById('ipay-native-css')) {
                  var style = document.createElement('style');
                  style.id = 'ipay-native-css';
                  style.textContent = '#pwa-install-banner, .pwa-install-banner, .btn-bluetooth-print { display: none !important; }';
                  document.head.appendChild(style);
                }

                // 2. Bersihkan elemen banner PWA jika ada di DOM
                var pwaBanner = document.getElementById('pwa-install-banner');
                if (pwaBanner) pwaBanner.remove();

                // 3. Update Indikator Halaman Profil
                var pwa = document.querySelectorAll('#profil-status-pwa');
                pwa.forEach(function(el) {
                  if (!el.dataset.fixed) {
                    el.dataset.fixed = 'true';
                    el.innerHTML = '<span style="color:#008779; background:#e6f7f5; padding:3px 8px; border-radius:12px; font-size:11px; font-weight:800;">✅ Terpasang (APK Native)</span>';
                  }
                });

                // 4. Polyfill window.print()
                window.print = function() {
                  try {
                    var rcpt = document.getElementById('receiptModal') ||
                               document.querySelector('.receipt-paper') ||
                               document.querySelector('.thermal-box-wrapper') ||
                               document.querySelector('.invoice-container') ||
                               document.querySelector('#receiptContent') ||
                               document.body;
                    var text = rcpt ? (rcpt.innerText || rcpt.textContent) : document.body.innerText;
                    if (window.PrintChannel) {
                      window.PrintChannel.postMessage(JSON.stringify({
                        type: 'receipt',
                        raw_text: text,
                        title: document.title || 'Struk Transaksi'
                      }));
                    }
                  } catch(e) {
                    console.error('[IPAY Print Bridge] Error:', e);
                  }
                };

                // 5. Polyfill window.open() & link target="_blank" agar selalu terbuka di WebView atau Download Launcher
                var _origOpen = window.open;
                window.open = function(url, target, features) {
                  if (url) {
                    window.location.href = url;
                    return null;
                  }
                  return _origOpen ? _origOpen.apply(this, arguments) : null;
                };

                if (!window._ipayBlankLinkPatched) {
                  window._ipayBlankLinkPatched = true;
                  document.addEventListener('click', function(e) {
                    var a = e.target.closest('a');
                    if (!a || !a.href || a.href.startsWith('javascript:')) return;

                    // Tangkap unduhan Blob lokal/JSON/File (mis. MuslimTrack backup)
                    if (a.hasAttribute('download') && (a.href.startsWith('blob:') || a.href.startsWith('data:'))) {
                      e.preventDefault();
                      var dlName = a.getAttribute('download') || 'file_ipay.json';
                      fetch(a.href).then(function(r) { return r.blob(); }).then(function(blob) {
                        var reader = new FileReader();
                        reader.onloadend = function() {
                          var b64 = (reader.result || '').split(',')[1] || '';
                          if (window.PrintChannel && b64) {
                            window.PrintChannel.postMessage(JSON.stringify({
                              type: 'file_download_data',
                              filename: dlName,
                              base64: b64
                            }));
                          }
                        };
                        reader.readAsDataURL(blob);
                      }).catch(function(err) {
                        console.error('[Blob Download] Error:', err);
                      });
                      return;
                    }

                    if (a.getAttribute('target') === '_blank') {
                      e.preventDefault();
                      window.location.href = a.href;
                    }
                  });
                }

                // 6. Hubungkan tombol Kasir di bottom nav atau sidebar ke POS Offline Native
                document.querySelectorAll('a[href*="/pos"], .nav-fab, .sidebar-item[href*="/pos"]').forEach(function(el) {
                  el.addEventListener('click', function(e) {
                    e.preventDefault();
                    e.stopPropagation();
                    window.openPosScreen();
                  });
                });
              })();
            """);

            // Injeksi FCM Token ke sesi Web
            await FcmService.instance.injectTokenToWeb(controller);

            // Tangani notifikasi yang diklik saat aplikasi sebelumnya dalam kondisi mati
            final pendingTap = FcmService.instance.consumePendingTapAction();
            if (pendingTap != null && mounted) {
              Future.delayed(const Duration(milliseconds: 350), () {
                if (mounted) {
                  _handleNotificationTapAction(pendingTap);
                }
              });
            }

            // Periksa pembaruan aplikasi hanya SEKALI saat awal buka aplikasi
            if (!_hasCheckedInitialUpdate && mounted) {
              _hasCheckedInitialUpdate = true;
              Future.delayed(const Duration(seconds: 2), () async {
                if (mounted) {
                  final hasUpdate = await AppUpdateService().checkForUpdate(context, silent: true);
                  // Jangan tampilkan dialog Apa yang Baru jika ada pembaruan versi yang belum diinstal
                  if (!hasUpdate && mounted) {
                    await AppUpdateService().showWhatsNewDialog(context, force: false);
                  }
                }
              });
            }
          },
          onWebResourceError: (WebResourceError error) {
            // Abaikan error minor (seperti favicon atau analytics gagal)
            if (error.isForMainFrame ?? true) {
              setState(() {
                _hasError = true;
                _errorMessage = error.description;
              });
            }
          },
        ),
      )
      // JEMBATAN 1: PRINTER CHANNEL (STRUK TRANSAKSI & PENGATURAN)
      ..addJavaScriptChannel(
        AppConfig.printChannelName,
        onMessageReceived: (JavaScriptMessage message) async {
          debugPrint('[PrintChannel] Message received: ${message.message}');
          if (!mounted) return;
          try {
            final decoded = jsonDecode(message.message);
            if (decoded is Map && (decoded['type'] == 'open_settings' || decoded['action'] == 'open_settings')) {
              Navigator.push(
                context,
                MaterialPageRoute(builder: (_) => const PrinterSettingsScreen()),
              );
              return;
            }
            if (decoded is Map && (decoded['type'] == 'open_pos' || decoded['action'] == 'open_pos')) {
              Navigator.push(
                context,
                MaterialPageRoute(builder: (_) => const PosMainScreen()),
              );
              return;
            }
            if (decoded is Map && (decoded['type'] == 'check_update' || decoded['action'] == 'check_update')) {
              AppUpdateService().checkForUpdate(context, silent: false);
              return;
            }
            if (decoded is Map && (decoded['type'] == 'whats_new' || decoded['action'] == 'whats_new')) {
              AppUpdateService().showWhatsNewDialog(context, force: true);
              return;
            }
            if (decoded is Map && (decoded['type'] == 'pick_contact' || decoded['action'] == 'pick_contact')) {
              final callbackId = (decoded['callback_id'] ?? '').toString();
              await _handleNativeContactPick(callbackId);
              return;
            }
            if (decoded is Map && decoded['type'] == 'pdf_download_data') {
              final b64 = (decoded['base64'] ?? '').toString();
              final filename = (decoded['filename'] ?? 'Dokumen_iPay.pdf').toString();
              final sourceUrl = (decoded['source_url'] ?? '').toString();
              if (b64.isNotEmpty) {
                final bytes = base64Decode(b64);
                if (mounted) {
                  await _showPdfActionBottomSheet(bytes, filename, sourceUrl);
                }
              }
              return;
            }
            if (decoded is Map && decoded['type'] == 'file_download_data') {
              final b64 = (decoded['base64'] ?? '').toString();
              final filename = (decoded['filename'] ?? 'backup_ipay.json').toString();
              if (b64.isNotEmpty) {
                final bytes = base64Decode(b64);
                final tempDir = await getTemporaryDirectory();
                final safeName = filename.replaceAll(RegExp(r'[^a-zA-Z0-9._-]'), '_');
                final file = File('${tempDir.path}/$safeName');
                await file.writeAsBytes(bytes, flush: true);
                await Share.shareXFiles([XFile(file.path)], text: 'Dokumen $safeName dari iPay');
              }
              return;
            }
            if (decoded is Map && decoded['type'] == 'pdf_error') {
              final msg = (decoded['message'] ?? 'Gagal mengunduh PDF').toString();
              if (mounted) {
                ScaffoldMessenger.of(context).showSnackBar(
                  SnackBar(content: Text('⚠️ $msg'), backgroundColor: Colors.red),
                );
              }
              return;
            }
          } catch (_) {}

          final payload = StrukPayload.fromMessage(message.message);

          // Coba ekstrak logo toko langsung dari DOM WebView jika payload belum menyertakan logo
          if (payload.logoBase64 == null || payload.logoBase64!.isEmpty) {
            try {
              final result = await _controller.runJavaScriptReturningResult('''
                (function() {
                  try {
                    var img = document.getElementById('storeReceiptLogo') || 
                              document.querySelector('.receipt-logo') || 
                              document.querySelector('#printableReceipt img') ||
                              document.querySelector('img[alt*="Logo"]');
                    if (img) {
                      if (img.complete && img.naturalWidth > 0) {
                        var c = document.createElement('canvas');
                        c.width = img.naturalWidth;
                        c.height = img.naturalHeight;
                        var ctx = c.getContext('2d');
                        ctx.fillStyle = '#FFFFFF';
                        ctx.fillRect(0, 0, c.width, c.height);
                        ctx.drawImage(img, 0, 0);
                        return c.toDataURL('image/png');
                      }
                      if (img.src) return img.src;
                    }
                  } catch(e) {}
                  return '';
                })()
              ''');

              String res = result.toString().trim();
              if (res.startsWith('"') && res.endsWith('"') && res.length > 2) {
                res = res.substring(1, res.length - 1);
              }
              res = res.replaceAll(r'\"', '"');

              if (res.isNotEmpty && res != 'null') {
                await payload.attachExtractedLogo(res);
              }
            } catch (e) {
              debugPrint('[PrintChannel] DOM logo extraction error: $e');
            }
          }

          // Cek preferensi metode cetak yang dipilih pengguna di Pengaturan
          final printMethod = await StorageService.instance.getPrintMethod();
          debugPrint('[PrintChannel] Print method chosen: $printMethod');

          // JALUR 1: APLIKASI RawBT POS
          if (printMethod == 'rawbt') {
            final ok = await PrinterService.instance.printViaRawBt(payload);
            if (!ok && mounted) {
              ScaffoldMessenger.of(context).showSnackBar(
                const SnackBar(
                  content: Text('⚠️ Gagal membuka RawBT. Pastikan aplikasi RawBT terpasang di HP Anda.'),
                  backgroundColor: Colors.orange,
                ),
              );
            }
            return;
          }

          // JALUR 2: SISTEM CETAK ANDROID (PDF / LASER)
          if (printMethod == 'pdf') {
            if (!mounted) return;
            await PrinterService.instance.printLaserOrPdf(context, payload);
            return;
          }

          // JALUR 3: BLUETOOTH THERMAL LANGSUNG (DIRECT NATIVE)
          final savedMac = await StorageService.instance.getSavedPrinterMac();
          if (savedMac != null && savedMac.isNotEmpty) {
            final success = await PrinterService.instance.printThermal(payload, targetMac: savedMac);
            if (mounted) {
              ScaffoldMessenger.of(context).showSnackBar(
                SnackBar(
                  content: Text(success ? '✅ Struk berhasil dicetak ke printer!' : '⚠️ Gagal mencetak ke printer tersimpan. Membuka dialog pilihan printer...'),
                  backgroundColor: success ? AppConfig.primaryTeal : Colors.orange,
                  duration: const Duration(seconds: 2),
                ),
              );
            }
            if (success) return;
          }

          if (mounted) {
            PrinterService.instance.showPrintSelectionModal(context, payload);
          }
        },
      )
      // JEMBATAN 2: STORAGE CHANNEL (PENYIMPANAN PERMANEN NATIVE)
      ..addJavaScriptChannel(
        AppConfig.storageChannelName,
        onMessageReceived: (JavaScriptMessage message) {
          debugPrint('[StorageChannel] Message received: ${message.message}');
          StorageService.instance.handleMessage(message.message, _controller);
        },
      );

    // Konfigurasi Khusus Android WebKit untuk performa maksimal & persistensi sesi Flask
    if (controller.platform is AndroidWebViewController) {
      final androidController = controller.platform as AndroidWebViewController;
      // Aktifkan DOM Storage, matikan overscroll jank, izinkan akses konten cepat
      androidController.setMediaPlaybackRequiresUserGesture(false);
      androidController.setOverScrollMode(WebViewOverScrollMode.never);
      androidController.setAllowContentAccess(true);
      androidController.setAllowFileAccess(true);

      // Konfigurasi Cookie Manager Android agar sesi login Flask tidak mudah logout
      final cookieManager = WebViewCookieManager();
      // Izinkan cookies
      cookieManager.setCookie(
        const WebViewCookie(
          name: 'gt_native_client',
          value: 'true',
          domain: 'ipay.my.id',
          path: '/',
        ),
      );
    }

    // Muat URL Produksi
    controller.loadRequest(Uri.parse(AppConfig.webUrl));
    _controller = controller;
  }

  Future<void> _handleNativeContactPick(String callbackId) async {
    Map<String, dynamic> payload = {
      'status': 'cancelled',
      'callback_id': callbackId,
    };
    try {
      final result = await _contactPickerChannel.invokeMethod('pickContact');
      if (result is Map) {
        payload = {
          'status': (result['status'] ?? 'cancelled').toString(),
          'phone': (result['phone'] ?? '').toString(),
          'name': (result['name'] ?? '').toString(),
          'message': (result['message'] ?? '').toString(),
          'callback_id': callbackId,
        };
      }
    } catch (e) {
      debugPrint('[ContactPicker] Error invoking native picker: $e');
      payload = {
        'status': 'error',
        'message': 'Gagal membuka buku kontak HP: $e',
        'callback_id': callbackId,
      };
    }

    if (!mounted) return;
    try {
      final encoded = jsonEncode(payload);
      await _controller.runJavaScript(
        'if (typeof window.__onNativeContactPicked === "function") { window.__onNativeContactPicked($encoded); }',
      );
    } catch (e) {
      debugPrint('[ContactPicker] Error sending contact to WebView: $e');
    }
  }

  Future<void> _handleRawBtUrl(String url) async {
    try {
      String base64Data = '';
      const prefix = 'rawbt:data:text/plain;base64,';
      if (url.startsWith(prefix)) {
        base64Data = url.substring(prefix.length);
      } else if (url.contains('base64,')) {
        base64Data = url.split('base64,').last;
      }
      if (base64Data.isNotEmpty) {
        final decodedBytes = base64.decode(base64Data);
        final rawText = utf8.decode(decodedBytes, allowMalformed: true);
        final payload = StrukPayload.fromPlainText(rawText);

        // Ekstrak logo dari DOM jika ada
        try {
          final result = await _controller.runJavaScriptReturningResult('''
            (function() {
              try {
                var img = document.getElementById('storeReceiptLogo') || 
                          document.querySelector('.receipt-logo') || 
                          document.querySelector('#printableReceipt img') ||
                          document.querySelector('img[alt*="Logo"]');
                if (img) {
                  if (img.complete && img.naturalWidth > 0) {
                    var c = document.createElement('canvas');
                    c.width = img.naturalWidth;
                    c.height = img.naturalHeight;
                    var ctx = c.getContext('2d');
                    ctx.fillStyle = '#FFFFFF';
                    ctx.fillRect(0, 0, c.width, c.height);
                    ctx.drawImage(img, 0, 0);
                    return c.toDataURL('image/png');
                  }
                  if (img.src) return img.src;
                }
              } catch(e) {}
              return '';
            })()
          ''');
          String res = result.toString().trim();
          if (res.startsWith('"') && res.endsWith('"') && res.length > 2) {
            res = res.substring(1, res.length - 1);
          }
          res = res.replaceAll(r'\"', '"');
          if (res.isNotEmpty && res != 'null') {
            await payload.attachExtractedLogo(res);
          }
        } catch (_) {}

        if (mounted) {
          PrinterService.instance.showPrintSelectionModal(context, payload);
        }
      }
    } catch (e) {
      debugPrint('[RawBT Intercept] Error: $e');
    }
  }

  Future<void> _handleWhatsAppUrl(String url) async {
    try {
      debugPrint('[WhatsApp Launcher] Opening: $url');
      final uri = Uri.tryParse(url);
      if (uri != null && await canLaunchUrl(uri)) {
        await launchUrl(uri, mode: LaunchMode.externalApplication);
        return;
      }

      // Fallback: Jika whatsapp:// tidak dapat dibuka, konversi ke link API web resmi WhatsApp
      if (url.startsWith('whatsapp://send?')) {
        final query = url.replaceFirst('whatsapp://send?', '');
        final fallbackUrl = 'https://api.whatsapp.com/send?$query';
        final fallbackUri = Uri.tryParse(fallbackUrl);
        if (fallbackUri != null && await canLaunchUrl(fallbackUri)) {
          await launchUrl(fallbackUri, mode: LaunchMode.externalApplication);
          return;
        }
      }

      // Jika WhatsApp tidak terpasang sama sekali
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            content: Text('Aplikasi WhatsApp tidak ditemukan di ponsel Anda.'),
            backgroundColor: Colors.orange,
            duration: Duration(seconds: 3),
          ),
        );
      }
    } catch (e) {
      debugPrint('[WhatsApp Launcher] Error: $e');
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text('Gagal membuka WhatsApp: $e'),
            backgroundColor: Colors.red,
          ),
        );
      }
    }
  }

  Future<void> _handleIntentUrl(String url) async {
    try {
      final uri = Uri.tryParse(url);
      if (uri != null && await canLaunchUrl(uri)) {
        await launchUrl(uri, mode: LaunchMode.externalApplication);
      }
    } catch (e) {
      debugPrint('[Intent Launcher] Error: $e');
    }
  }

  Future<void> _handleExternalDownloadUrl(String url) async {
    try {
      // Pastikan untuk link /download/sop-paket-data tetap memuat PDF mentah di browser luar
      String targetUrl = url;
      if (targetUrl.contains('/download/sop-paket-data') && !targetUrl.contains('raw=1')) {
        targetUrl = targetUrl.contains('?') ? '$targetUrl&raw=1' : '$targetUrl?raw=1';
      }
      final uri = Uri.tryParse(targetUrl);
      if (uri != null) {
        final launched = await launchUrl(uri, mode: LaunchMode.externalApplication);
        if (!launched && mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            const SnackBar(
              content: Text('Tidak dapat membuka browser untuk mengunduh file.'),
              backgroundColor: Colors.orange,
            ),
          );
        }
      }
    } catch (e) {
      debugPrint('[External Download] Error: $e');
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Gagal memulai unduhan: $e'), backgroundColor: Colors.red),
        );
      }
    }
  }

  Future<void> _downloadPdfViaWebView(String url) async {
    try {
      String targetUrl = url;
      String defaultName = 'Dokumen_iPay.pdf';
      if (targetUrl.contains('sop-paket-data')) {
        defaultName = 'SOP_Transaksi_Paket_Data_IPAY.pdf';
        if (!targetUrl.contains('raw=1')) {
          targetUrl = targetUrl.contains('?') ? '$targetUrl&raw=1' : '$targetUrl?raw=1';
        }
      } else if (targetUrl.contains('rekening-koran') || targetUrl.contains('download-pdf')) {
        defaultName = 'Rekening_Koran_iPay.pdf';
      }

      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            content: Text('⏳ Menyiapkan dokumen PDF...'),
            duration: Duration(seconds: 2),
          ),
        );
      }

      final encodedUrl = jsonEncode(targetUrl);
      final encodedDefault = jsonEncode(defaultName);
      await _controller.runJavaScript('''
        (async function() {
          try {
            var resp = await fetch($encodedUrl, { credentials: 'include' });
            if (!resp.ok) {
              if (window.PrintChannel) {
                window.PrintChannel.postMessage(JSON.stringify({
                  type: 'pdf_error',
                  message: 'Gagal mengunduh PDF (HTTP ' + resp.status + ')'
                }));
              }
              return;
            }
            var ctype = (resp.headers.get('content-type') || '').toLowerCase();
            if (ctype.indexOf('text/html') !== -1) {
              if (window.PrintChannel) {
                window.PrintChannel.postMessage(JSON.stringify({
                  type: 'pdf_error',
                  message: 'Dokumen belum tersedia atau sesi login berakhir. Silakan muat ulang halaman.'
                }));
              }
              return;
            }
            var disp = resp.headers.get('content-disposition') || '';
            var fname = $encodedDefault;
            var idx = disp.indexOf('filename=');
            if (idx !== -1) {
              fname = disp.substring(idx + 9).split(';')[0].replace(/["']/g, '').trim();
            }
            var blob = await resp.blob();
            var reader = new FileReader();
            reader.onloadend = function() {
              var res = reader.result || '';
              var b64 = res.indexOf(',') !== -1 ? res.split(',')[1] : '';
              if (window.PrintChannel) {
                window.PrintChannel.postMessage(JSON.stringify({
                  type: 'pdf_download_data',
                  filename: fname,
                  source_url: $encodedUrl,
                  base64: b64
                }));
              }
            };
            reader.readAsDataURL(blob);
          } catch (err) {
            if (window.PrintChannel) {
              window.PrintChannel.postMessage(JSON.stringify({
                type: 'pdf_error',
                message: 'Gagal memproses unduhan: ' + err
              }));
            }
          }
        })();
      ''');
    } catch (e) {
      debugPrint('[PDF Download] Error: $e');
    }
  }

  Future<void> _showPdfActionBottomSheet(
    Uint8List bytes,
    String filename,
    String sourceUrl,
  ) async {
    if (!mounted) return;
    final bool isPublicDoc = sourceUrl.contains('sop-paket-data');

    await showModalBottomSheet(
      context: context,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(22)),
      ),
      backgroundColor: Colors.white,
      builder: (sheetCtx) {
        return SafeArea(
          child: Padding(
            padding: const EdgeInsets.fromLTRB(20, 14, 20, 22),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Center(
                  child: Container(
                    width: 40,
                    height: 4,
                    decoration: BoxDecoration(
                      color: Colors.grey.shade300,
                      borderRadius: BorderRadius.circular(2),
                    ),
                  ),
                ),
                const SizedBox(height: 16),
                Row(
                  children: [
                    Container(
                      padding: const EdgeInsets.all(10),
                      decoration: BoxDecoration(
                        color: const Color(0xFFFEE2E2),
                        borderRadius: BorderRadius.circular(12),
                      ),
                      child: const Icon(Icons.picture_as_pdf_rounded, color: Color(0xFFDC2626), size: 26),
                    ),
                    const SizedBox(width: 12),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          const Text(
                            'Dokumen PDF Siap!',
                            style: TextStyle(fontSize: 16, fontWeight: FontWeight.w800, color: AppConfig.textDark),
                          ),
                          const SizedBox(height: 2),
                          Text(
                            filename,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(fontSize: 12, color: AppConfig.textMuted, fontWeight: FontWeight.w600),
                          ),
                        ],
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 18),
                ElevatedButton.icon(
                  style: ElevatedButton.styleFrom(
                    backgroundColor: AppConfig.primaryTeal,
                    foregroundColor: Colors.white,
                    padding: const EdgeInsets.symmetric(vertical: 13),
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                  icon: const Icon(Icons.visibility_rounded, size: 20),
                  label: const Text('Pratinjau & Simpan PDF / Cetak', style: TextStyle(fontWeight: FontWeight.w700)),
                  onPressed: () async {
                    Navigator.pop(sheetCtx);
                    await Printing.layoutPdf(
                      onLayout: (_) async => bytes,
                      name: filename,
                    );
                  },
                ),
                const SizedBox(height: 10),
                OutlinedButton.icon(
                  style: OutlinedButton.styleFrom(
                    foregroundColor: AppConfig.primaryDark,
                    side: const BorderSide(color: AppConfig.primaryTeal, width: 1.4),
                    padding: const EdgeInsets.symmetric(vertical: 13),
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                  icon: const Icon(Icons.share_rounded, size: 19),
                  label: const Text('Bagikan / Buka di Aplikasi PDF', style: TextStyle(fontWeight: FontWeight.w700)),
                  onPressed: () async {
                    Navigator.pop(sheetCtx);
                    await Printing.sharePdf(bytes: bytes, filename: filename);
                  },
                ),
                if (isPublicDoc && sourceUrl.isNotEmpty) ...[
                  const SizedBox(height: 10),
                  TextButton.icon(
                    icon: const Icon(Icons.open_in_browser_rounded, size: 18, color: AppConfig.textMuted),
                    label: const Text(
                      'Unduh Langsung via Browser Eksternal',
                      style: TextStyle(fontSize: 12.5, fontWeight: FontWeight.w700, color: AppConfig.textMuted),
                    ),
                    onPressed: () async {
                      Navigator.pop(sheetCtx);
                      await _handleExternalDownloadUrl(sourceUrl);
                    },
                  ),
                ],
              ],
            ),
          ),
        );
      },
    );
  }

  Future<bool> _handleWillPop() async {
    if (await _controller.canGoBack()) {
      await _controller.goBack();
      return false; // Jangan keluar aplikasi, mundur di web history
    }

    if (!mounted) return true;

    // Tampilkan konfirmasi keluar aplikasi
    final shouldExit = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
        title: const Text('Keluar Aplikasi?', style: TextStyle(fontWeight: FontWeight.w800)),
        content: const Text('Apakah Anda yakin ingin menutup aplikasi IPAY?'),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx, false),
            child: const Text('Batal', style: TextStyle(color: Colors.grey)),
          ),
          ElevatedButton(
            style: ElevatedButton.styleFrom(
              backgroundColor: AppConfig.primaryTeal,
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8)),
            ),
            onPressed: () => Navigator.pop(ctx, true),
            child: const Text('Ya, Keluar', style: TextStyle(color: Colors.white)),
          ),
        ],
      ),
    );

    return shouldExit ?? false;
  }

  @override
  Widget build(BuildContext context) {
    return AnnotatedRegion<SystemUiOverlayStyle>(
      value: const SystemUiOverlayStyle(
        statusBarColor: AppConfig.primaryTeal,
        statusBarIconBrightness: Brightness.light,
        systemNavigationBarColor: Colors.white,
        systemNavigationBarIconBrightness: Brightness.dark,
      ),
      child: PopScope(
        canPop: false,
        onPopInvokedWithResult: (didPop, result) async {
          if (didPop) return;
          final canExit = await _handleWillPop();
          if (canExit && context.mounted) {
            SystemNavigator.pop();
          }
        },
        child: Scaffold(
          backgroundColor: Colors.white,
          body: SafeArea(
            top: true,
            bottom: false,
            child: Stack(
              children: [
                // WEBVIEW LAYAR PENUH (NATIVE FULLSCREEN TANPA DUPLIKASI APPBAR)
                if (!_hasError)
                  WebViewWidget(controller: _controller)
                else
                  _buildErrorView(),

                // LINEAR PROGRESS BAR SAAT MEMUAT HALAMAN
                if (_loadingProgress < 100 && !_hasError)
                  Positioned(
                    top: 0,
                    left: 0,
                    right: 0,
                    child: LinearProgressIndicator(
                      value: _loadingProgress / 100.0,
                      backgroundColor: Colors.transparent,
                      valueColor: const AlwaysStoppedAnimation<Color>(AppConfig.primaryTeal),
                      minHeight: 2.5,
                    ),
                  ),
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildErrorView() {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(28.0),
        child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            Container(
              width: 80,
              height: 80,
              decoration: BoxDecoration(
                color: AppConfig.primaryLight,
                shape: BoxShape.circle,
              ),
              child: const Icon(Icons.wifi_off_rounded, size: 40, color: AppConfig.primaryTeal),
            ),
            const SizedBox(height: 20),
            const Text(
              'Gagal Memuat Halaman',
              style: TextStyle(fontSize: 18, fontWeight: FontWeight.w800, color: AppConfig.textDark),
            ),
            const SizedBox(height: 8),
            Text(
              'Periksa koneksi internet Anda dan coba muat ulang portal iPay.\n($_errorMessage)',
              textAlign: TextAlign.center,
              style: const TextStyle(fontSize: 12, color: AppConfig.textMuted),
            ),
            const SizedBox(height: 24),
            ElevatedButton.icon(
              style: ElevatedButton.styleFrom(
                backgroundColor: AppConfig.primaryTeal,
                foregroundColor: Colors.white,
                padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 12),
                shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
              ),
              icon: const Icon(Icons.refresh_rounded),
              label: const Text('Coba Lagi', style: TextStyle(fontWeight: FontWeight.w700)),
              onPressed: () {
                _controller.reload();
              },
            ),
          ],
        ),
      ),
    );
  }

}
