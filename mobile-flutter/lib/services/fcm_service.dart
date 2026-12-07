import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:path_provider/path_provider.dart';
import 'package:permission_handler/permission_handler.dart';
import 'package:webview_flutter/webview_flutter.dart';
import '../config/app_config.dart';
import 'storage_service.dart';

/// Top-level background handler untuk pesan FCM saat aplikasi ditutup / di background.
/// Android otomatis menampilkan banner notification jika payload berisi blok `notification`.
@pragma('vm:entry-point')
Future<void> firebaseMessagingBackgroundHandler(RemoteMessage message) async {
  try {
    await Firebase.initializeApp();
    debugPrint('[FCM Background] Received: ${message.messageId} | ${message.notification?.title}');
  } catch (e) {
    debugPrint('[FCM Background] Init skipped: $e');
  }
}

/// Representasi aksi ketika pengguna mengetuk notifikasi HP Android
class NotificationTapAction {
  final String action; // 'app_update' | 'open_url'
  final String link;
  final String title;
  final String body;
  final String type;

  const NotificationTapAction({
    required this.action,
    required this.link,
    this.title = '',
    this.body = '',
    this.type = 'info',
  });

  factory NotificationTapAction.fromMap(Map<String, dynamic> data) {
    final rawLink = (data['link'] ?? '/').toString().trim();
    final link = rawLink.isEmpty ? '/' : rawLink;
    final rawAction = (data['action'] ?? '').toString().trim().toLowerCase();
    final action = rawAction.isNotEmpty
        ? rawAction
        : (link.toLowerCase().contains('/download/apk') ? 'app_update' : 'open_url');
    return NotificationTapAction(
      action: action,
      link: link,
      title: (data['title'] ?? '').toString(),
      body: (data['big_text'] ?? data['body'] ?? '').toString(),
      type: (data['type'] ?? 'info').toString(),
    );
  }

  Map<String, dynamic> toMap() => {
        'action': action,
        'link': link,
        'title': title,
        'body': body,
        'type': type,
      };
}

/// Definisi kanal notifikasi Android ala Shopee / Tokopedia
class IpayNotificationChannels {
  static const AndroidNotificationChannel transactions = AndroidNotificationChannel(
    'ipay_transactions',
    'Transaksi & Deposit',
    description: 'Status transaksi pulsa/PPOB sukses, gagal/refund, deposit masuk, dan perubahan saldo.',
    importance: Importance.max,
    playSound: true,
    enableVibration: true,
  );

  static const AndroidNotificationChannel promo = AndroidNotificationChannel(
    'ipay_promo',
    'Promo, Bonus & Pengumuman',
    description: 'Promo cashback, pengumuman admin, klaim poin, dan komisi VIP.',
    importance: Importance.high,
    playSound: true,
    enableVibration: true,
  );

  static const AndroidNotificationChannel updates = AndroidNotificationChannel(
    'ipay_updates',
    'Pembaruan Aplikasi IPAY',
    description: 'Informasi rilis versi terbaru aplikasi IPAY Android.',
    importance: Importance.high,
    playSound: true,
    enableVibration: true,
  );

  static const AndroidNotificationChannel support = AndroidNotificationChannel(
    'ipay_support',
    'Bantuan CS & Keamanan Akun',
    description: 'Balasan tiket CS, peringatan gangguan sistem, dan keamanan login perangkat.',
    importance: Importance.max,
    playSound: true,
    enableVibration: true,
  );

  static const AndroidNotificationChannel general = AndroidNotificationChannel(
    'ipay_general',
    'Notifikasi Umum IPAY',
    description: 'Informasi dan pembaruan umum dari aplikasi IPAY.',
    importance: Importance.high,
    playSound: true,
    enableVibration: true,
  );

  static const List<AndroidNotificationChannel> all = [
    transactions,
    promo,
    updates,
    support,
    general,
  ];

  static AndroidNotificationChannel resolve(String? channelId) {
    switch ((channelId ?? '').trim()) {
      case 'ipay_transactions':
        return transactions;
      case 'ipay_promo':
        return promo;
      case 'ipay_updates':
        return updates;
      case 'ipay_support':
        return support;
      default:
        return general;
    }
  }
}

/// Layanan Push Notification (Firebase Cloud Messaging + Local Heads-Up Banner)
class FcmService {
  static FcmService? _instance;
  final FlutterLocalNotificationsPlugin _localNotifications = FlutterLocalNotificationsPlugin();
  final StreamController<NotificationTapAction> _tapController =
      StreamController<NotificationTapAction>.broadcast();
  final StreamController<String> _tokenController =
      StreamController<String>.broadcast();

  bool _isInitialized = false;
  bool _initStarted = false;
  bool _localNotifReady = false;
  bool _permissionRequested = false;
  bool _topicsSubscribed = false;
  String? _fcmToken;
  String _statusDetail = 'initializing';
  NotificationTapAction? _pendingTapAction;

  FcmService._();

  static FcmService get instance {
    _instance ??= FcmService._();
    return _instance!;
  }

  String? get fcmToken => _fcmToken;
  bool get isInitialized => _isInitialized;
  String get statusDetail => _statusDetail;
  Stream<NotificationTapAction> get onNotificationTap => _tapController.stream;
  Stream<String> get onTokenReady => _tokenController.stream;

  /// Mengambil dan menghapus aksi tap tertunda (mis. saat app dibuka dari kondisi mati)
  NotificationTapAction? consumePendingTapAction() {
    final action = _pendingTapAction;
    _pendingTapAction = null;
    return action;
  }

  /// Inisialisasi aman TANPA dialog permission blocking sebelum Activity/UI siap.
  /// Urutan wajib: Local Channels -> Firebase.initializeApp -> Listeners -> Token + Retry -> Topics.
  Future<void> init() async {
    if (_initStarted) return;
    _initStarted = true;

    // 1. Buat Android Notification Channels terlebih dahulu (NON-BLOCKING, tanpa minta permission di sini!)
    await _initLocalNotificationsChannelsOnly();

    // 2. Inisialisasi Firebase Core
    try {
      if (Firebase.apps.isEmpty) {
        await Firebase.initializeApp();
      }
      _isInitialized = true;
      _statusDetail = 'firebase_ready';
      debugPrint('[FCM] Firebase successfully initialized.');
    } catch (e) {
      _statusDetail = 'firebase_init_failed';
      debugPrint('[FCM] Firebase.initializeApp skipped/failed: $e');
      return;
    }

    final messaging = FirebaseMessaging.instance;

    // 3. Pasang seluruh listener FCM segera agar tidak ada pesan yang terlewat
    try {
      await messaging.setForegroundNotificationPresentationOptions(
        alert: true,
        badge: true,
        sound: true,
      );
    } catch (_) {}

    FirebaseMessaging.onMessage.listen((RemoteMessage message) {
      debugPrint('[FCM] Foreground message: ${message.notification?.title ?? message.data['title']}');
      showRichLocalNotification(message);
    });

    FirebaseMessaging.onMessageOpenedApp.listen((RemoteMessage message) {
      debugPrint('[FCM] Notification tapped (background): ${message.data}');
      _emitTapAction(NotificationTapAction.fromMap(_extractPayloadData(message)));
    });

    try {
      final initialMessage = await messaging.getInitialMessage();
      if (initialMessage != null) {
        debugPrint('[FCM] App launched from notification: ${initialMessage.data}');
        _emitTapAction(NotificationTapAction.fromMap(_extractPayloadData(initialMessage)));
      }
    } catch (e) {
      debugPrint('[FCM] getInitialMessage warning: $e');
    }

    messaging.onTokenRefresh.listen((newToken) async {
      if (newToken.isEmpty) return;
      await _onTokenObtained(newToken);
    });

    // 4. Ambil FCM Token dengan retry otomatis (tahan cold-start Google Play Services)
    await _fetchAndSyncTokenWithRetry(messaging);

    // 5. Subscribe ke topic global (ipay_all & ipay_updates) dengan retry otomatis
    await _subscribeTopicsWithRetry(messaging);
  }

  /// Meminta izin notifikasi Android 13+ (POST_NOTIFICATIONS) SETELAH UI/Activity pertama tampil.
  /// Aman dari deadlock pre-Activity dan tidak bentrok dengan FirebaseMessaging.requestPermission().
  Future<void> requestNotificationPermissionAfterUiReady() async {
    if (_permissionRequested) return;
    _permissionRequested = true;

    try {
      if (Platform.isAndroid) {
        final status = await Permission.notification.status;
        if (!status.isGranted) {
          final res = await Permission.notification.request();
          debugPrint('[FCM] Android POST_NOTIFICATIONS permission result: $res');
        } else {
          debugPrint('[FCM] Android POST_NOTIFICATIONS already granted.');
        }
      } else if (_isInitialized) {
        final settings = await FirebaseMessaging.instance.requestPermission(
          alert: true,
          badge: true,
          sound: true,
        );
        debugPrint('[FCM] iOS notification permission: ${settings.authorizationStatus}');
      }
    } catch (e) {
      debugPrint('[FCM] Permission request warning: $e');
    }

    // Setelah dialog izin selesai, pastikan token & topic tersinkronisasi
    if (_isInitialized) {
      final messaging = FirebaseMessaging.instance;
      if (_fcmToken == null || _fcmToken!.isEmpty) {
        unawaited(_fetchAndSyncTokenWithRetry(messaging));
      } else {
        unawaited(_registerTokenToBackend(_fcmToken!));
      }
      if (!_topicsSubscribed) {
        unawaited(_subscribeTopicsWithRetry(messaging));
      }
    }
  }

  Future<void> _fetchAndSyncTokenWithRetry(FirebaseMessaging messaging) async {
    for (int attempt = 1; attempt <= 3; attempt++) {
      try {
        final token = await messaging.getToken().timeout(const Duration(seconds: 12));
        if (token != null && token.isNotEmpty) {
          await _onTokenObtained(token);
          return;
        }
      } catch (e) {
        debugPrint('[FCM] getToken attempt $attempt failed: $e');
      }
      if (attempt < 3) {
        await Future.delayed(Duration(seconds: attempt * 3));
      }
    }
    if (_fcmToken == null || _fcmToken!.isEmpty) {
      _statusDetail = 'token_unavailable';
    }
  }

  Future<void> _onTokenObtained(String token) async {
    _fcmToken = token;
    _statusDetail = 'active';
    debugPrint('[FCM] Token obtained (${token.length} chars).');
    try {
      await StorageService.instance.setString('gt_fcm_token', token);
    } catch (_) {}

    if (!_tokenController.isClosed) {
      _tokenController.add(token);
    }
    await _registerTokenToBackend(token);
  }

  Future<void> _subscribeTopicsWithRetry(FirebaseMessaging messaging) async {
    for (int attempt = 1; attempt <= 3; attempt++) {
      try {
        await messaging.subscribeToTopic('ipay_all').timeout(const Duration(seconds: 12));
        await messaging.subscribeToTopic('ipay_updates').timeout(const Duration(seconds: 12));
        _topicsSubscribed = true;
        debugPrint('[FCM] Subscribed to topics: ipay_all, ipay_updates');
        return;
      } catch (e) {
        debugPrint('[FCM] Topic subscribe attempt $attempt warning: $e');
      }
      if (attempt < 3) {
        await Future.delayed(Duration(seconds: attempt * 3));
      }
    }
  }

  Future<void> _initLocalNotificationsChannelsOnly() async {
    if (_localNotifReady) return;
    try {
      const androidSettings = AndroidInitializationSettings('@mipmap/launcher_icon');
      const initSettings = InitializationSettings(android: androidSettings);

      await _localNotifications.initialize(
        initSettings,
        onDidReceiveNotificationResponse: (NotificationResponse response) {
          final payloadStr = response.payload;
          if (payloadStr != null && payloadStr.isNotEmpty) {
            try {
              final decoded = jsonDecode(payloadStr);
              if (decoded is Map<String, dynamic>) {
                _emitTapAction(NotificationTapAction.fromMap(decoded));
              }
            } catch (e) {
              debugPrint('[FCM] Error decoding local notification payload: $e');
            }
          }
        },
      );

      // Daftarkan seluruh Android Notification Channels (Android 8.0+) — TANPA requestNotificationsPermission di sini
      final androidPlugin = _localNotifications
          .resolvePlatformSpecificImplementation<AndroidFlutterLocalNotificationsPlugin>();
      if (androidPlugin != null) {
        for (final channel in IpayNotificationChannels.all) {
          await androidPlugin.createNotificationChannel(channel);
        }
      }

      _localNotifReady = true;
    } catch (e) {
      debugPrint('[FCM] Local notifications init skipped: $e');
    }
  }

  Map<String, dynamic> _extractPayloadData(RemoteMessage message) {
    final map = Map<String, dynamic>.from(message.data);
    if (message.notification?.title != null && (map['title'] == null || map['title'].toString().isEmpty)) {
      map['title'] = message.notification!.title;
    }
    if (message.notification?.body != null && (map['body'] == null || map['body'].toString().isEmpty)) {
      map['body'] = message.notification!.body;
    }
    return map;
  }

  void _emitTapAction(NotificationTapAction action) {
    _pendingTapAction = action;
    if (!_tapController.isClosed) {
      _tapController.add(action);
    }
  }

  /// Mengunduh gambar banner notifikasi ke folder cache sementara (timeout 6 detik)
  Future<String?> _downloadNotificationImage(String imageUrl) async {
    final cleanUrl = imageUrl.trim();
    if (!cleanUrl.startsWith('http://') && !cleanUrl.startsWith('https://')) {
      return null;
    }
    final client = HttpClient();
    client.connectionTimeout = const Duration(seconds: 6);
    try {
      final request = await client.getUrl(Uri.parse(cleanUrl));
      request.headers.set('User-Agent', 'IPAY_NATIVE_APP/${AppConfig.appVersion}');
      final response = await request.close().timeout(const Duration(seconds: 6));
      if (response.statusCode != 200) return null;

      final bytes = await consolidateHttpClientResponseBytes(response);
      if (bytes.isEmpty || bytes.length > 3 * 1024 * 1024) return null;

      final dir = await getTemporaryDirectory();
      final path = '${dir.path}/fcm_banner_${DateTime.now().millisecondsSinceEpoch}.jpg';
      final file = File(path);
      await file.writeAsBytes(bytes, flush: true);
      return path;
    } catch (e) {
      debugPrint('[FCM] Failed to download notification image: $e');
      return null;
    } finally {
      client.close();
    }
  }

  /// Menampilkan banner heads-up Android informatif (BigPicture jika bergambar, atau BigText)
  Future<void> showRichLocalNotification(RemoteMessage message) async {
    if (!_localNotifReady) {
      await _initLocalNotificationsChannelsOnly();
    }
    if (!_localNotifReady) return;

    final data = _extractPayloadData(message);
    final title = (data['title'] ?? message.notification?.title ?? 'IPAY').toString().trim();
    final shortBody = (data['body'] ?? message.notification?.body ?? '').toString().trim();
    final bigText = (data['big_text'] ?? shortBody).toString().trim();
    final rawImageUrl = (data['image_url'] ??
            message.notification?.android?.imageUrl ??
            message.notification?.apple?.imageUrl ??
            '')
        .toString()
        .trim();
    final channel = IpayNotificationChannels.resolve(
      (data['channel_id'] ?? message.notification?.android?.channelId)?.toString(),
    );

    StyleInformation styleInfo;
    AndroidBitmap<Object>? largeIcon;

    final localImgPath = rawImageUrl.isNotEmpty ? await _downloadNotificationImage(rawImageUrl) : null;
    if (localImgPath != null) {
      final imgBitmap = FilePathAndroidBitmap(localImgPath);
      largeIcon = imgBitmap;
      styleInfo = BigPictureStyleInformation(
        imgBitmap,
        largeIcon: imgBitmap,
        contentTitle: title,
        summaryText: bigText.isNotEmpty ? bigText : shortBody,
        hideExpandedLargeIcon: true,
      );
    } else {
      styleInfo = BigTextStyleInformation(
        bigText.isNotEmpty ? bigText : shortBody,
        contentTitle: title,
        summaryText: 'IPAY • ${channel.name}',
      );
    }

    final androidDetails = AndroidNotificationDetails(
      channel.id,
      channel.name,
      channelDescription: channel.description,
      importance: Importance.max,
      priority: Priority.high,
      playSound: true,
      enableVibration: true,
      color: AppConfig.primaryTeal,
      icon: '@mipmap/launcher_icon',
      largeIcon: largeIcon,
      styleInformation: styleInfo,
      ticker: title,
    );

    final notifId = DateTime.now().millisecondsSinceEpoch.remainder(100000);
    await _localNotifications.show(
      notifId,
      title,
      shortBody,
      NotificationDetails(android: androidDetails),
      payload: jsonEncode(NotificationTapAction.fromMap(data).toMap()),
    );
  }

  /// Mendaftarkan token perangkat ke backend Flask secara langsung (dengan 2x retry)
  Future<void> _registerTokenToBackend(String token) async {
    for (int attempt = 1; attempt <= 2; attempt++) {
      final client = HttpClient();
      client.connectionTimeout = const Duration(seconds: 8);
      try {
        final uri = Uri.parse('${AppConfig.baseUrl}/api/fcm/register');
        final request = await client.postUrl(uri);
        request.headers.set('Content-Type', 'application/json; charset=utf-8');
        request.headers.set('User-Agent', 'IPAY_NATIVE_APP/${AppConfig.appVersion}');
        final body = jsonEncode({
          'token': token,
          'platform': Platform.isIOS ? 'ios' : 'android',
          'app_version': AppConfig.appVersion,
        });
        request.add(utf8.encode(body));
        final response = await request.close().timeout(const Duration(seconds: 8));
        await response.drain<void>();
        debugPrint('[FCM] Direct token sync HTTP ${response.statusCode}');
        if (response.statusCode == 200) {
          client.close();
          return;
        }
      } catch (e) {
        debugPrint('[FCM] Direct token sync attempt $attempt error: $e');
      } finally {
        client.close();
      }
      if (attempt < 2) {
        await Future.delayed(const Duration(seconds: 3));
      }
    }
  }

  /// Menyuntikkan (Inject) FCM_TOKEN ke dalam sesi WebView agar terikat dengan akun yang sedang login
  Future<void> injectTokenToWeb(WebViewController controller) async {
    final token = _fcmToken ?? await StorageService.instance.getString('gt_fcm_token');
    final hasToken = token != null && token.isNotEmpty;
    final safeToken = hasToken ? token.replaceAll("'", '').replaceAll('"', '').replaceAll('\n', '') : '';

    try {
      final badgeHtml = hasToken
          ? '<span style="color:#008779; background:#e6f7f5; padding:3px 8px; border-radius:12px; font-size:11px; font-weight:800;">✅ Aktif (FCM v${AppConfig.appVersion})</span>'
          : '<span style="color:#b45309; background:#fef3c7; padding:3px 8px; border-radius:12px; font-size:11px; font-weight:800;">⏳ Menghubungkan FCM...</span>';

      final jsCode = """
        (function() {
          window.IPAY_FCM_ACTIVE = ${_isInitialized && hasToken ? 'true' : 'false'};
          window.IPAY_FCM_STATUS = '$_statusDetail';
          document.querySelectorAll('#profil-status-notif').forEach(function(el) {
            el.innerHTML = '$badgeHtml';
          });
          ${hasToken ? """
          window.GARUDATEL_FCM_TOKEN = '$safeToken';
          if (typeof window.onReceiveFcmToken === 'function') {
            window.onReceiveFcmToken('$safeToken');
          }
          window.dispatchEvent(new CustomEvent('fcm_token_ready', { detail: { token: '$safeToken' } }));
          """ : ""}
        })();
      """;

      await controller.runJavaScript(jsCode);
    } catch (e) {
      debugPrint('[FCM] Error injecting token to web: $e');
    }
  }
}
