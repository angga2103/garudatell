import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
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

  bool _isInitialized = false;
  bool _localNotifReady = false;
  String? _fcmToken;
  NotificationTapAction? _pendingTapAction;

  FcmService._();

  static FcmService get instance {
    _instance ??= FcmService._();
    return _instance!;
  }

  String? get fcmToken => _fcmToken;
  bool get isInitialized => _isInitialized;
  Stream<NotificationTapAction> get onNotificationTap => _tapController.stream;

  /// Mengambil dan menghapus aksi tap tertunda (mis. saat app dibuka dari kondisi mati)
  NotificationTapAction? consumePendingTapAction() {
    final action = _pendingTapAction;
    _pendingTapAction = null;
    return action;
  }

  /// Inisialisasi Local Notification Channels & Firebase Cloud Messaging secara aman
  Future<void> init() async {
    await _initLocalNotifications();

    try {
      await Firebase.initializeApp();
      _isInitialized = true;
      debugPrint('[FCM] Firebase successfully initialized.');

      final messaging = FirebaseMessaging.instance;

      // Minta izin notifikasi (Android 13+ POST_NOTIFICATIONS & iOS)
      final settings = await messaging.requestPermission(
        alert: true,
        badge: true,
        sound: true,
        announcement: false,
        carPlay: false,
        criticalAlert: false,
        provisional: false,
      );
      debugPrint('[FCM] Notification authorization status: ${settings.authorizationStatus}');

      // Tampilkan notifikasi di foreground juga pada iOS jika nanti dipakai
      await messaging.setForegroundNotificationPresentationOptions(
        alert: true,
        badge: true,
        sound: true,
      );

      // Subscribe ke topic global agar semua HP otomatis terima broadcast & info update APK
      try {
        await messaging.subscribeToTopic('ipay_all');
        await messaging.subscribeToTopic('ipay_updates');
        debugPrint('[FCM] Subscribed to topics: ipay_all, ipay_updates');
      } catch (topicErr) {
        debugPrint('[FCM] Topic subscription warning: $topicErr');
      }

      // Ambil FCM Token perangkat & daftarkan ke backend
      _fcmToken = await messaging.getToken();
      if (_fcmToken != null && _fcmToken!.isNotEmpty) {
        debugPrint('[FCM] Token retrieved (${_fcmToken!.length} chars).');
        await StorageService.instance.setString('gt_fcm_token', _fcmToken!);
        unawaited(_registerTokenToBackend(_fcmToken!));
      }

      // Dengarkan jika token di-refresh oleh Google Play Services
      messaging.onTokenRefresh.listen((newToken) async {
        _fcmToken = newToken;
        await StorageService.instance.setString('gt_fcm_token', newToken);
        debugPrint('[FCM] Token refreshed.');
        unawaited(_registerTokenToBackend(newToken));
      });

      // 1. Pesan masuk saat aplikasi sedang dibuka (FOREGROUND) -> Tampilkan Heads-Up Banner + BigText
      FirebaseMessaging.onMessage.listen((RemoteMessage message) {
        debugPrint('[FCM] Foreground message: ${message.notification?.title ?? message.data['title']}');
        showRichLocalNotification(message);
      });

      // 2. Pengguna mengetuk notifikasi saat aplikasi di BACKGROUND
      FirebaseMessaging.onMessageOpenedApp.listen((RemoteMessage message) {
        debugPrint('[FCM] Notification tapped (background): ${message.data}');
        _emitTapAction(NotificationTapAction.fromMap(_extractPayloadData(message)));
      });

      // 3. Pengguna membuka aplikasi dari notifikasi saat aplikasi MATI (TERMINATED)
      final initialMessage = await messaging.getInitialMessage();
      if (initialMessage != null) {
        debugPrint('[FCM] App launched from notification: ${initialMessage.data}');
        _emitTapAction(NotificationTapAction.fromMap(_extractPayloadData(initialMessage)));
      }
    } catch (e) {
      debugPrint('[FCM] Notice: Firebase initialization skipped or google-services.json not yet added ($e). App will run normally.');
    }
  }

  Future<void> _initLocalNotifications() async {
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

      // Daftarkan seluruh Android Notification Channels (Android 8.0+)
      final androidPlugin = _localNotifications
          .resolvePlatformSpecificImplementation<AndroidFlutterLocalNotificationsPlugin>();
      if (androidPlugin != null) {
        for (final channel in IpayNotificationChannels.all) {
          await androidPlugin.createNotificationChannel(channel);
        }
        // Pastikan izin POST_NOTIFICATIONS diminta pada Android 13+
        await androidPlugin.requestNotificationsPermission();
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

  /// Menampilkan banner heads-up Android informatif yang bisa diperluas (BigTextStyle)
  Future<void> showRichLocalNotification(RemoteMessage message) async {
    if (!_localNotifReady) {
      await _initLocalNotifications();
    }
    if (!_localNotifReady) return;

    final data = _extractPayloadData(message);
    final title = (data['title'] ?? message.notification?.title ?? 'IPAY').toString().trim();
    final shortBody = (data['body'] ?? message.notification?.body ?? '').toString().trim();
    final bigText = (data['big_text'] ?? shortBody).toString().trim();
    final channel = IpayNotificationChannels.resolve(
      (data['channel_id'] ?? message.notification?.android?.channelId)?.toString(),
    );

    final bigTextStyle = BigTextStyleInformation(
      bigText.isNotEmpty ? bigText : shortBody,
      contentTitle: title,
      summaryText: 'IPAY • ${channel.name}',
    );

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
      styleInformation: bigTextStyle,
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

  /// Mendaftarkan token perangkat ke backend Flask secara langsung (tanpa menunggu login)
  Future<void> _registerTokenToBackend(String token) async {
    final client = HttpClient();
    client.connectionTimeout = const Duration(seconds: 6);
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
      final response = await request.close().timeout(const Duration(seconds: 6));
      await response.drain<void>();
      debugPrint('[FCM] Direct token sync HTTP ${response.statusCode}');
    } catch (e) {
      debugPrint('[FCM] Direct token sync skipped: $e');
    } finally {
      client.close();
    }
  }

  /// Menyuntikkan (Inject) FCM_TOKEN ke dalam sesi WebView agar terikat dengan akun yang sedang login
  Future<void> injectTokenToWeb(WebViewController controller) async {
    final token = _fcmToken ?? await StorageService.instance.getString('gt_fcm_token');
    if (token == null || token.isEmpty) return;

    final safeToken = token.replaceAll("'", '').replaceAll('"', '').replaceAll('\n', '');
    try {
      final jsCode = """
        (function() {
          window.GARUDATEL_FCM_TOKEN = '$safeToken';
          window.IPAY_FCM_ACTIVE = ${_isInitialized ? 'true' : 'false'};
          if (typeof window.onReceiveFcmToken === 'function') {
            window.onReceiveFcmToken('$safeToken');
          }
          window.dispatchEvent(new CustomEvent('fcm_token_ready', { detail: { token: '$safeToken' } }));
        })();
      """;

      await controller.runJavaScript(jsCode);
    } catch (e) {
      debugPrint('[FCM] Error injecting token to web: $e');
    }
  }
}
