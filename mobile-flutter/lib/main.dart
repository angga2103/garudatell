import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:provider/provider.dart';
import 'config/app_config.dart';
import 'providers/pos_provider.dart';
import 'providers/printer_provider.dart';
import 'screens/webview_screen.dart';
import 'screens/printer_settings_screen.dart';
import 'services/fcm_service.dart';
import 'services/storage_service.dart';

void main() async {
  WidgetsFlutterBinding.ensureInitialized();

  // Daftarkan background message handler FCM sebelum runApp
  try {
    FirebaseMessaging.onBackgroundMessage(firebaseMessagingBackgroundHandler);
  } catch (_) {}

  // Set system UI style (status bar transparan)
  SystemChrome.setSystemUIOverlayStyle(
    const SystemUiOverlayStyle(
      statusBarColor: Colors.transparent,
      statusBarIconBrightness: Brightness.dark,
    ),
  );

  // Inisialisasi Native Storage lebih dulu agar siap menyimpan token FCM, lalu jalankan FCM non-blocking
  await StorageService.instance.init();
  FcmService.instance.init();

  runApp(
    MultiProvider(
      providers: [
        ChangeNotifierProvider(create: (_) => PrinterProvider()),
        ChangeNotifierProvider(create: (_) => PosProvider()..init()),
      ],
      child: const GarudaTelApp(),
    ),
  );
}

class GarudaTelApp extends StatelessWidget {
  const GarudaTelApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: AppConfig.appName,
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        useMaterial3: true,
        primaryColor: AppConfig.primaryTeal,
        colorScheme: ColorScheme.fromSeed(
          seedColor: AppConfig.primaryTeal,
          primary: AppConfig.primaryTeal,
          secondary: AppConfig.accent,
          surface: Colors.white,
        ),
        scaffoldBackgroundColor: Colors.white,
        fontFamily: 'Roboto',
      ),
      home: const WebViewScreen(),
      routes: {
        '/web': (_) => const WebViewScreen(),
        '/printer': (_) => const PrinterSettingsScreen(),
      },
      onGenerateRoute: (settings) {
        if (settings.name == '/printer' || (settings.name?.contains('printer') ?? false)) {
          return MaterialPageRoute(builder: (_) => const PrinterSettingsScreen());
        }
        return MaterialPageRoute(builder: (_) => const WebViewScreen());
      },
    );
  }
}
