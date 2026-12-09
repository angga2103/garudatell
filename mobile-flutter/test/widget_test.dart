import 'package:mobile_flutter/models/pos_customer.dart';
import 'package:mobile_flutter/models/pos_shift.dart';
import 'package:mobile_flutter/models/pos_cash_flow.dart';
import 'package:mobile_flutter/models/pos_debt.dart';
import 'package:mobile_flutter/models/pos_consignment_payment.dart';
import 'package:mobile_flutter/models/pos_stock_movement.dart';
import 'package:mobile_flutter/services/pos_database_service.dart';
import 'package:esc_pos_utils_plus/esc_pos_utils_plus.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:mobile_flutter/config/app_config.dart';
import 'package:mobile_flutter/models/pos_cart_item.dart';
import 'package:mobile_flutter/models/pos_product.dart';
import 'package:mobile_flutter/models/pos_product_unit.dart';
import 'package:mobile_flutter/models/pos_transaction.dart';
import 'package:mobile_flutter/providers/pos_provider.dart';
import 'package:mobile_flutter/providers/printer_provider.dart';
import 'package:mobile_flutter/services/pos_excel_service.dart';
import 'package:mobile_flutter/services/pos_product_helper.dart';
import 'package:mobile_flutter/services/pos_whatsapp_service.dart';
import 'package:flutter/services.dart';
import 'package:mobile_flutter/services/pos_keyboard_handler.dart';
import 'package:mobile_flutter/services/printer_service.dart';
import 'package:mobile_flutter/services/fcm_service.dart';
import 'package:mobile_flutter/services/storage_service.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('AppConfig Tests', () {
    test('Configures production URL and Channel names correctly', () {
      expect(AppConfig.webUrl, equals('https://ipay.my.id'));
      expect(AppConfig.printChannelName, equals('PrintChannel'));
      expect(AppConfig.storageChannelName, equals('StorageChannel'));
    });
  });

  group('StorageService Unit Tests', () {
    setUp(() {
      SharedPreferences.setMockInitialValues({});
    });

    test('Stores and retrieves key-value pairs', () async {
      final storage = StorageService.instance;
      await storage.setString('test_key', 'test_value');
      final val = await storage.getString('test_key');
      expect(val, equals('test_value'));
    });

    test('Stores and retrieves saved printer MAC address', () async {
      final storage = StorageService.instance;
      await storage.setSavedPrinterMac('00:11:22:33:44:55');
      final mac = await storage.getSavedPrinterMac();
      expect(mac, equals('00:11:22:33:44:55'));
    });

    test('Handles JSON message from StorageChannel correctly', () async {
      final storage = StorageService.instance;
      const jsonMsg = '{"action":"set","key":"agent_pref","value":"dark_mode"}';
      await storage.handleMessage(jsonMsg, null);

      final val = await storage.getString('agent_pref');
      expect(val, equals('dark_mode'));
    });
  });

  group('PrinterService & StrukPayload Unit Tests', () {
    test('Parses JSON Struk from Web correctly', () {
      const jsonStruk = '{"storeName":"KONTER GARUDA","refId":"GT-100234","product":"Pulsa Telkomsel 10K","amount":"Rp 12.000","sn":"1234567890","status":"BERHASIL"}';
      final payload = StrukPayload.fromMessage(jsonStruk);

      expect(payload.storeName, equals('KONTER GARUDA'));
      expect(payload.refId, equals('GT-100234'));
      expect(payload.productName, equals('Pulsa Telkomsel 10K'));
      expect(payload.amount, equals('Rp 12.000'));
      expect(payload.sn, equals('1234567890'));
      expect(payload.status, equals('BERHASIL'));
    });

    test('Parses Plain Text ESC-POS Struk from Web', () {
      const plainText = 'STRUK TRANSAKSI GARUDATEL\\nNo: GT-999\\nTotal: Rp 50.000';
      final payload = StrukPayload.fromMessage(plainText);

      expect(payload.rawText, equals(plainText));
      expect(payload.storeName, isNull);
    });

    test('Generates non-empty ESC/POS bytes from StrukPayload', () {
      final payload = StrukPayload(
        rawText: 'Sample text',
        storeName: 'GARUDATEL CELL',
        refId: 'TRX-12345',
        productName: 'Indosat 10GB',
        amount: 'Rp 25.000',
        sn: '9988776655',
      );

      final bytes = PrinterService.instance.generateEscPosBytes(payload);
      expect(bytes, isNotEmpty);
      expect(bytes.length, greaterThan(20));
    });

    test('Formats two columns with precise dynamic spacing', () {
      final service = PrinterService.instance;
      // 58mm default width: 32 chars
      final line58 = service.formatTwoColumns('Kopi Susu', 'Rp 18.000', maxChars: 32);
      expect(line58.length, equals(32));
      expect(line58.startsWith('Kopi Susu'), isTrue);
      expect(line58.endsWith('Rp 18.000'), isTrue);

      // 80mm width: 48 chars
      final line80 = service.formatTwoColumns('Croissant Butter', 'Rp 22.000', maxChars: 48);
      expect(line80.length, equals(48));
      expect(line80.startsWith('Croissant Butter'), isTrue);
      expect(line80.endsWith('Rp 22.000'), isTrue);
    });

    test('Handles paper size switching between 58mm and 80mm', () async {
      SharedPreferences.setMockInitialValues({});
      final service = PrinterService.instance;

      await service.setPaperSize(PaperSize.mm58);
      expect(service.paperSize, equals(PaperSize.mm58));
      expect(service.maxCharsPerLine, equals(32));
      expect(service.dividerLine.length, equals(32));

      await service.setPaperSize(PaperSize.mm80);
      expect(service.paperSize, equals(PaperSize.mm80));
      expect(service.maxCharsPerLine, equals(48));
      expect(service.dividerLine.length, equals(48));
    });
  });

  group('PrinterProvider State Tests', () {
    setUp(() {
      SharedPreferences.setMockInitialValues({});
    });

    test('Initializes with default properties', () {
      final provider = PrinterProvider();
      expect(provider.isConnected, isFalse);
      expect(provider.connectedMac, isNull);
      expect(provider.isScanning, isFalse);
      expect(provider.availableDevices, isEmpty);
      expect(provider.paperSize, equals(PaperSize.mm58));
      expect(provider.errorMessage, isNull);
    });

    test('Can update paper size in state', () async {
      final provider = PrinterProvider();
      await provider.setPaperSize(PaperSize.mm80);
      expect(provider.paperSize, equals(PaperSize.mm80));
    });
  });

  group('Offline POS & Excel Models Tests', () {
    test('PosProduct model parses and converts to Map correctly', () {
      final p = PosProduct(
        id: 1,
        kode: 'BRG-001',
        nama: 'Kopi Susu Aren Botol',
        unit: 'botol',
        hargaDasar: 10000,
        hargaJual: 15000,
        beratGr: 250,
        stok: 20,
        kategori: 'Minuman',
        penitip: 'Dapur Bu Siti',
      );

      expect(p.isConsignment, isTrue);
      expect(p.isUnlimitedStock, isFalse);
      expect(p.profitMargin, equals(5000));

      final map = p.toMap();
      expect(map['kode'], equals('BRG-001'));
      expect(map['penitip'], equals('Dapur Bu Siti'));

      final fromMap = PosProduct.fromMap(map);
      expect(fromMap.nama, equals('Kopi Susu Aren Botol'));
      expect(fromMap.hargaJual, equals(15000));
    });

    test('PosCartItem calculates dynamic price, discount, profit, and below-cost alert', () {
      final p = PosProduct(
        kode: 'BRG-002',
        nama: 'Keripik Tempe Renyah',
        unit: 'bks',
        hargaDasar: 8000,
        hargaJual: 12000,
        beratGr: 100,
        stok: 10,
        kategori: 'Snack',
      );

      final cartItem = PosCartItem(product: p, qty: 2);
      expect(cartItem.subtotal, equals(24000));
      expect(cartItem.isPriceModified, isFalse);
      expect(cartItem.isBelowCost, isFalse);

      // Ubah harga jual dinamis menjadi harga grosir (misal 10.000 / bks)
      cartItem.actualPrice = 10000;
      expect(cartItem.isPriceModified, isTrue);
      expect(cartItem.subtotal, equals(20000));
      expect(cartItem.discountAmount, equals(4000));
      expect(cartItem.profitAmount, equals(4000));
      expect(cartItem.isBelowCost, isFalse);

      // Jual rugi / cuci gudang di bawah modal (misal 7.000 / bks)
      cartItem.actualPrice = 7000;
      expect(cartItem.isBelowCost, isTrue);
      expect(cartItem.profitAmount, equals(-2000));
    });

    test('PosExcelService generates valid Excel template bytes', () {
      final bytes = PosExcelService.instance.generateTemplateBytes();
      expect(bytes.isNotEmpty, isTrue);
    });

    test('PosTransactionItem and PosTransaction handle partial returns accurately', () {
      final item1 = PosTransactionItem(
        id: 1,
        transactionId: 10,
        productKode: 'MN-001',
        productName: 'Kopi Susu Aren',
        unit: 'cup',
        costPrice: 7000,
        normalPrice: 15000,
        soldPrice: 15000,
        qty: 3,
        returnedQty: 1, // 1 cup dikembalikan/diretur
        subtotal: 45000,
        profit: 24000,
      );

      expect(item1.activeQty, equals(2));
      expect(item1.activeSubtotal, equals(30000));
      expect(item1.activeProfit, equals(16000));
      expect(item1.isPartiallyReturned, isTrue);
      expect(item1.isFullyReturned, isFalse);

      final item2 = PosTransactionItem(
        id: 2,
        transactionId: 10,
        productKode: 'KS-001',
        productName: 'Roti Bakar',
        unit: 'pcs',
        costPrice: 5000,
        normalPrice: 7000,
        soldPrice: 7000,
        qty: 1,
        returnedQty: 1, // Diretur penuh
        subtotal: 7000,
        profit: 2000,
        penitip: 'Pak Joko',
        dueToPenitip: 5000,
      );

      expect(item2.activeQty, equals(0));
      expect(item2.isFullyReturned, isTrue);
      expect(item2.activeDueToPenitip, equals(0.0));

      final returnRecord = PosTransactionReturn(
        transactionId: 10,
        invoiceNo: 'POS-20261103-001',
        productKode: 'KS-001',
        productName: 'Roti Bakar',
        qtyReturned: 1,
        refundAmount: 7000,
        reason: 'Kemasan rusak',
        createdAt: DateTime.now(),
      );

      final trx = PosTransaction(
        invoiceNo: 'POS-20261103-001',
        dateTime: DateTime.now(),
        totalAmount: 30000, // sisa setelah refund 7000 dan retur kopi
        normalAmount: 52000,
        discountAmount: 0,
        profitAmount: 16000,
        cashPaid: 55000,
        changeDue: 3000,
        status: 'PARTIAL_RETURN',
        items: [item1, item2],
        returns: [returnRecord],
      );

      expect(trx.isPartiallyReturned, isTrue);
      expect(trx.isCancelled, isFalse);
      expect(trx.totalActiveItemsQty, equals(2));
      expect(trx.totalReturnedQty, equals(2));
      expect(trx.totalRefundedAmount, equals(7000));
    });
  });

  group('PosProductHelper Auto-Generate Code Tests', () {
    test('Generates valid code with formula 3-5 uppercase letters + hyphen + 4 random digits', () {
      final code1 = PosProductHelper.generateCodeFromName('Kopi Susu Gula Aren');
      final codePattern = RegExp(r'^[A-Z]{3,5}-\d{4}$');
      expect(codePattern.hasMatch(code1), isTrue);
      expect(code1.startsWith('KSGA-'), isTrue);

      final code2 = PosProductHelper.generateCodeFromName('Air Galon Isi Ulang');
      expect(codePattern.hasMatch(code2), isTrue);
      expect(code2.startsWith('AGIU-'), isTrue);
    });

    test('Handles single-word product names properly', () {
      final code = PosProductHelper.generateCodeFromName('Beras');
      final codePattern = RegExp(r'^[A-Z]{3,5}-\d{4}$');
      expect(codePattern.hasMatch(code), isTrue);
      expect(code.startsWith('BERAS-'), isTrue);
    });

    test('Handles short or special character names properly', () {
      final codeShort = PosProductHelper.generateCodeFromName('Es');
      expect(codeShort, isNotEmpty);
      expect(codeShort.contains('-'), isTrue);

      final codeSpecial = PosProductHelper.generateCodeFromName('Kue Cubit (Pandan) #1');
      final codePattern = RegExp(r'^[A-Z]{3,5}-\d{4}$');
      expect(codePattern.hasMatch(codeSpecial), isTrue);
    });

    test('Avoids collision when generated code already exists', () {
      final existing = <String>{};
      for (int i = 0; i < 20; i++) {
        final code = PosProductHelper.generateCodeFromName('Kopi Susu Aren', existingCodes: existing);
        expect(existing.contains(code), isFalse);
        existing.add(code);
      }
      expect(existing.length, equals(20));
    });

    test('Generates GS1 In-Store numeric code with prefix 20 and exactly 10 digits', () {
      final code = PosProductHelper.generateNumericCode();
      expect(code.length, equals(10));
      expect(code.startsWith('20'), isTrue);
      final numericPattern = RegExp(r'^20\d{8}$');
      expect(numericPattern.hasMatch(code), isTrue);
    });

    test('Numeric code generator avoids collisions', () {
      final existing = <String>{};
      for (int i = 0; i < 20; i++) {
        final code = PosProductHelper.generateNumericCode(existingCodes: existing);
        expect(existing.contains(code), isFalse);
        expect(code.startsWith('20'), isTrue);
        existing.add(code);
      }
      expect(existing.length, equals(20));
    });
  });

  group('PosProduct with Offline Image Path Tests', () {
    test('Serializes and deserializes imagePath correctly', () {
      final product = PosProduct(
        id: 101,
        kode: 'KSA-1234',
        nama: 'Kopi Susu Aren',
        unit: 'cup',
        hargaDasar: 8000,
        hargaJual: 15000,
        stok: 50,
        kategori: 'Minuman',
        imagePath: '/data/user/0/com.garudatel.ipay/app_flutter/product_images/prod_1234.jpg',
      );

      final map = product.toMap();
      expect(map['image_path'], equals('/data/user/0/com.garudatel.ipay/app_flutter/product_images/prod_1234.jpg'));

      final fromMapProduct = PosProduct.fromMap(map);
      expect(fromMapProduct.imagePath, equals(product.imagePath));
      expect(fromMapProduct.nama, equals(product.nama));

      final updated = product.copyWith(imagePath: '/new/path.jpg');
      expect(updated.imagePath, equals('/new/path.jpg'));
      expect(updated.kode, equals(product.kode));
    });
  });

  group('PosWhatsappService Receipt Formatting Tests', () {
    test('Generates clean, elegant digital receipt for customer', () {
      final item1 = PosTransactionItem(
        productKode: 'AGIU-1001',
        productName: 'Air Galon Isi Ulang',
        unit: 'galon',
        qty: 2,
        normalPrice: 6700,
        soldPrice: 6700,
        subtotal: 13400,
        costPrice: 4000,
        profit: 5400,
      );

      final item2 = PosTransactionItem(
        productKode: 'AC-1002',
        productName: 'Adaptor Charger 2A',
        unit: 'pcs',
        qty: 1,
        normalPrice: 25000,
        soldPrice: 45000, // Harga diubah kasir naik
        subtotal: 45000,
        costPrice: 18000,
        profit: 27000,
      );

      final trx = PosTransaction(
        invoiceNo: 'POS-20261106-99001',
        dateTime: DateTime(2026, 11, 6, 14, 30),
        totalAmount: 58400,
        normalAmount: 38400,
        discountAmount: 0,
        profitAmount: 32400,
        cashPaid: 60000,
        changeDue: 1600,
        paymentMethod: 'Tunai',
        cashierName: 'Budi Kasir',
        status: 'PAID',
        items: [item1, item2],
      );

      final receipt = PosWhatsappService.instance.generateReceiptText(
        trx: trx,
        storeName: 'TOKO IPAY SENTOSA',
      );

      expect(receipt.contains('STRUK PEMBELIAN - TOKO IPAY SENTOSA'), isTrue);
      expect(receipt.contains('POS-20261106-99001'), isTrue);
      expect(receipt.contains('Kasir    : Budi Kasir'), isTrue);
      expect(receipt.contains('2x Air Galon Isi Ulang'), isTrue);
      expect(receipt.contains('1x Adaptor Charger 2A'), isTrue);
      expect(receipt.contains('TOTAL     : Rp 58.400'), isTrue);
      expect(receipt.contains('Kembalian : Rp 1.600'), isTrue);
      // Memastikan TIDAK ADA teks internal audit seperti 'Diskon Khusus' atau 'Harga Normal' pada struk pembeli
      expect(receipt.contains('Diskon Khusus'), isFalse);
      expect(receipt.contains('Bawah Modal'), isFalse);
    });

    test('Generates detailed shift closing report text for WhatsApp', () {
      final shift = PosShift(
        cashierName: 'Ahmad Kasir',
        openedAt: DateTime(2026, 11, 8, 8, 0),
        closedAt: DateTime(2026, 11, 8, 16, 0),
        startingCash: 100000,
        totalCashSales: 450000,
        totalQrisSales: 200000,
        totalDebtSales: 50000,
        totalCashIn: 25000,
        totalCashOut: 15000,
        expectedCash: 560000,
        actualCash: 560000,
        cashDifference: 0,
        totalTransactions: 18,
        status: 'CLOSED',
        notes: 'Semua lancar aman',
      );

      final report = PosWhatsappService.instance.generateShiftReportText(
        shift: shift,
        storeName: 'IPAY STORE',
      );

      expect(report.contains('LAPORAN REKAP TUTUP KASIR (SHIFT)'), isTrue);
      expect(report.contains('IPAY STORE'), isTrue);
      expect(report.contains('Ahmad Kasir'), isTrue);
      expect(report.contains('Rp 100.000'), isTrue);
      expect(report.contains('Rp 450.000'), isTrue);
      expect(report.contains('Rp 200.000'), isTrue);
      expect(report.contains('Rp 560.000'), isTrue);
      expect(report.contains('PAS (SESUAI)'), isTrue);
      expect(report.contains('Semua lancar aman'), isTrue);
    });
  });

  group('PosShift & Cashier Shift Tests', () {
    test('Calculates expected cash and difference correctly', () {
      final shift = PosShift(
        cashierName: 'Andi Kasir',
        openedAt: DateTime(2026, 11, 8, 8, 0),
        startingCash: 200000,
        totalCashSales: 550000,
        totalCashIn: 50000,   // tambahan modal kasir
        totalCashOut: 30000,  // beli lakban operasional
        actualCash: 770000,
      );

      // Expected = 200k + 550k + 50k - 30k = 770k
      expect(shift.calculatedExpectedCash, equals(770000.0));
      // Actual 770k -> Difference = 0
      final diff = shift.actualCash - shift.calculatedExpectedCash;
      expect(diff, equals(0.0));
    });

    test('Detects cash shortages accurately', () {
      final shift = PosShift(
        cashierName: 'Siti Kasir',
        openedAt: DateTime(2026, 11, 8, 8, 0),
        startingCash: 100000,
        totalCashSales: 200000,
        totalCashIn: 0,
        totalCashOut: 0,
        actualCash: 280000, // Hilang 20rb
      );

      final diff = shift.actualCash - shift.calculatedExpectedCash;
      expect(diff, equals(-20000.0));
    });

    test('Serializes toMap and fromMap accurately', () {
      final now = DateTime.now();
      final shift = PosShift(
        id: 1,
        cashierName: 'Budi Kasir',
        openedAt: now,
        startingCash: 150000,
        expectedCash: 350000,
        actualCash: 350000,
        cashDifference: 0,
        status: 'OPEN',
      );

      final map = shift.toMap();
      final parsed = PosShift.fromMap(map);
      expect(parsed.id, equals(1));
      expect(parsed.cashierName, equals('Budi Kasir'));
      expect(parsed.startingCash, equals(150000.0));
      expect(parsed.status, equals('OPEN'));
    });
  });

  group('PosCashFlow Petty Cash Tests', () {
    test('Handles Cash IN and Cash OUT correctly', () {
      final now = DateTime.now();
      final cashIn = PosCashFlow(
        type: 'IN',
        amount: 50000,
        category: 'Modal Tambahan',
        note: 'Pecahan kecil dari bos',
        cashierName: 'Kasir 1',
        createdAt: now,
      );
      expect(cashIn.isCashIn, isTrue);
      expect(cashIn.isCashOut, isFalse);

      final cashOut = PosCashFlow(
        type: 'OUT',
        amount: 15000,
        category: 'Operasional',
        note: 'Beli kertas struk thermal',
        cashierName: 'Kasir 1',
        createdAt: now,
      );
      expect(cashOut.isCashOut, isTrue);
      expect(cashOut.isCashIn, isFalse);

      final mapOut = cashOut.toMap();
      final parsedOut = PosCashFlow.fromMap(mapOut);
      expect(parsedOut.amount, equals(15000.0));
      expect(parsedOut.category, equals('Operasional'));
    });
  });

  group('PosCustomerDebt & Piutang Warung Tests', () {
    test('Calculates remaining amount, paid status, and overdue status correctly', () {
      final yesterday = DateTime.now().subtract(const Duration(days: 1));
      final debt = PosCustomerDebt(
        id: 10,
        invoiceNo: 'POS-20261108-001',
        customerName: 'Bu Ani Warung',
        customerPhone: '08123456789',
        totalAmount: 150000,
        paidAmount: 50000,
        remainingAmount: 100000,
        dueDate: yesterday,
        status: 'PARTIAL',
        createdAt: DateTime.now(),
        updatedAt: DateTime.now(),
      );

      expect(debt.remainingAmount, equals(100000.0));
      expect(debt.isPaid, isFalse);
      expect(debt.isPartial, isTrue);
      expect(debt.isOverdue, isTrue); // Karena dueDate kemarin dan belum lunas
    });

    test('Fully paid debt is marked isPaid even if overdue date has passed', () {
      final pastDate = DateTime.now().subtract(const Duration(days: 5));
      final paidDebt = PosCustomerDebt(
        id: 11,
        invoiceNo: 'POS-20261108-002',
        customerName: 'Pak Budi',
        totalAmount: 75000,
        paidAmount: 75000,
        remainingAmount: 0,
        dueDate: pastDate,
        status: 'PAID',
        createdAt: DateTime.now(),
        updatedAt: DateTime.now(),
      );

      expect(paidDebt.isPaid, isTrue);
      expect(paidDebt.isOverdue, isFalse); // Lunas tidak pernah dianggap overdue
    });
  });

  group('PrinterService Barcode Labels & Shift Receipt Tests', () {
    test('Generates compact, paper-saving barcode & qr label bytes without redundant store name and sku text', () {
      final product = PosProduct(
        kode: '2012345678',
        nama: 'Kopi Kapal Api Special',
        kategori: 'Minuman',
        unit: 'pcs',
        hargaDasar: 2500,
        hargaJual: 3500,
        stok: 50,
      );

      final barcodeBytes = PrinterService.instance.generateBarcodeLabelBytes(
        product,
        qty: 1,
        isQr: false,
      );

      expect(barcodeBytes, isNotEmpty);
      final barcodeStr = String.fromCharCodes(barcodeBytes);
      expect(barcodeStr.contains('Kopi Kapal Api Special'), isTrue);
      expect(barcodeStr.contains('3.500'), isTrue);
      // Redundant store name & SKU label removed for paper saving
      expect(barcodeStr.contains('GARUDATEL IPAY'), isFalse);
      expect(barcodeStr.contains('SKU:'), isFalse);

      final qrBytes = PrinterService.instance.generateBarcodeLabelBytes(
        product,
        qty: 1,
        isQr: true,
      );
      final qrStr = String.fromCharCodes(qrBytes);
      expect(qrStr.contains('Kopi Kapal Api Special'), isTrue);
      expect(qrStr.contains('2012345678'), isTrue);
      expect(qrStr.contains('SKU:'), isFalse);
    });

    test('Generates shift closing thermal receipt bytes with discrepancy report', () {
      final shift = PosShift(
        id: 1,
        cashierName: 'Budi Kasir',
        openedAt: DateTime(2026, 11, 8, 8, 0),
        closedAt: DateTime(2026, 11, 8, 20, 0),
        startingCash: 200000,
        expectedCash: 850000,
        actualCash: 850000,
        cashDifference: 0,
        totalCashSales: 600000,
        totalNonCashSales: 50000,
        totalCashIn: 80000,
        totalCashOut: 30000,
        totalTransactions: 35,
        status: 'CLOSED',
      );

      final bytes = PrinterService.instance.generateShiftReceiptBytes(
        shift,
        [],
        storeName: 'TOKO IPAY CELL',
      );

      expect(bytes, isNotEmpty);
      expect(bytes.length, greaterThan(50));
    });
  });

  group('PosCustomer & Customer Master Tests', () {
    test('PosCustomer model parses and converts to Map correctly', () {
      final now = DateTime.now();
      final customer = PosCustomer(
        id: 1,
        name: 'Pak Haji Rohman',
        phone: '081234567890',
        address: 'Jl. Merdeka No. 45',
        notes: 'Pelanggan setia warung sembako',
        totalDebt: 75000,
        activeDebtCount: 2,
        totalSpent: 500000,
        transactionCount: 15,
        createdAt: now,
        updatedAt: now,
      );

      expect(customer.displayName, equals('Pak Haji Rohman'));
      expect(customer.hasActiveDebt, isTrue);
      expect(customer.totalDebt, equals(75000));
      expect(customer.activeDebtCount, equals(2));

      final map = customer.toMap();
      expect(map['name'], equals('Pak Haji Rohman'));
      expect(map['phone'], equals('081234567890'));

      final restored = PosCustomer.fromMap(map);
      expect(restored.name, equals('Pak Haji Rohman'));
      expect(restored.phone, equals('081234567890'));
      expect(restored.address, equals('Jl. Merdeka No. 45'));
    });

    test('Customer without debt reports hasActiveDebt as false', () {
      final now = DateTime.now();
      final customer = PosCustomer(
        name: 'Siti Aminah',
        totalDebt: 0,
        activeDebtCount: 0,
        createdAt: now,
        updatedAt: now,
      );
      expect(customer.hasActiveDebt, isFalse);
    });

    test('PosCustomer copyWith updates fields properly', () {
      final now = DateTime.now();
      final customer = PosCustomer(name: 'Andi', phone: '08111', createdAt: now, updatedAt: now);
      final updated = customer.copyWith(name: 'Andi Saputra', totalDebt: 25000);
      expect(updated.name, equals('Andi Saputra'));
      expect(updated.phone, equals('08111'));
      expect(updated.totalDebt, equals(25000));
    });
  });

  group('Shift Management: Cash Drawer vs QRIS Cash Flow Tests', () {
    test('Calculated physical expected cash excludes QRIS and Debt sales from cash drawer', () {
      final shift = PosShift(
        cashierName: 'Budi Kasir',
        openedAt: DateTime.now(),
        startingCash: 100000,   // Modal awal fisik di laci
        totalCashSales: 450000, // Uang fisik dari transaksi tunai
        totalQrisSales: 250000, // Non-tunai QRIS langsung ke bank (tidak di laci)
        totalDebtSales: 50000,  // Kasbon piutang (belum ada uang fisik)
        totalCashIn: 50000,     // Kas masuk fisik (tukar uang receh dari bos)
        totalCashOut: 20000,    // Kas keluar fisik (beli token listrik/galon)
      );

      // Verifikasi: uang fisik laci kasir seharusnya = 100.000 + 450.000 + 50.000 - 20.000 = 580.000
      expect(shift.calculatedExpectedCash, equals(580000));

      // Verifikasi: Total omset penjualan toko = 450.000 (Tunai) + 250.000 (QRIS) + 50.000 (Kasbon) = 750.000
      expect(shift.totalSales, equals(750000));
    });

    test('Shift difference calculation correctly flags PAS, LEBIH, dan KURANG', () {
      // Kasus 1: Uang fisik pas
      final shiftPas = PosShift(
        cashierName: 'Budi',
        openedAt: DateTime.now(),
        startingCash: 100000,
        expectedCash: 300000,
        actualCash: 300000,
        cashDifference: 0,
      );
      expect(shiftPas.cashDifference, equals(0));

      // Kasus 2: Uang fisik kurang (selisih minus)
      final shiftKurang = PosShift(
        cashierName: 'Budi',
        openedAt: DateTime.now(),
        startingCash: 100000,
        expectedCash: 300000,
        actualCash: 280000,
        cashDifference: -20000,
      );
      expect(shiftKurang.cashDifference, equals(-20000));

      // Kasus 3: Uang fisik lebih
      final shiftLebih = PosShift(
        cashierName: 'Budi',
        openedAt: DateTime.now(),
        startingCash: 100000,
        expectedCash: 300000,
        actualCash: 310000,
        cashDifference: 10000,
      );
      expect(shiftLebih.cashDifference, equals(10000));
    });

    test('Shift formatted duration outputs readable text', () {
      final start = DateTime(2026, 11, 8, 8, 0);
      final end = DateTime(2026, 11, 8, 16, 30);
      final shift = PosShift(
        cashierName: 'Kasir 1',
        openedAt: start,
        closedAt: end,
      );
      expect(shift.formattedDuration, equals('8 Jam 30 Mnt'));
    });
  });

  group('PosTransaction Customer & Payment Method Tests', () {
    test('Default transaction assigns customer as Umum', () {
      final trx = PosTransaction(
        invoiceNo: 'TRX-DEFAULT-001',
        dateTime: DateTime.now(),
        totalAmount: 50000,
        cashPaid: 50000,
        changeDue: 0,
        paymentMethod: 'Tunai',
        items: [],
      );

      expect(trx.customerName, equals('Umum'));
      expect(trx.customerId, isNull);
    });

    test('Transaction preserves customer name, phone and shiftId', () {
      final trx = PosTransaction(
        invoiceNo: 'TRX-QRIS-002',
        dateTime: DateTime.now(),
        customerId: 5,
        customerName: 'Ibu Ratna',
        customerPhone: '081999888777',
        shiftId: 12,
        totalAmount: 125000,
        cashPaid: 125000,
        changeDue: 0,
        paymentMethod: 'QRIS',
        items: [],
      );

      expect(trx.customerId, equals(5));
      expect(trx.customerName, equals('Ibu Ratna'));
      expect(trx.customerPhone, equals('081999888777'));
      expect(trx.shiftId, equals(12));
      expect(trx.paymentMethod, equals('QRIS'));

      final map = trx.toMap();
      expect(map['customer_id'], equals(5));
      expect(map['customer_name'], equals('Ibu Ratna'));
      expect(map['payment_method'], equals('QRIS'));
      expect(map['shift_id'], equals(12));

      final restored = PosTransaction.fromMap(map);
      expect(restored.customerName, equals('Ibu Ratna'));
      expect(restored.paymentMethod, equals('QRIS'));
      expect(restored.shiftId, equals(12));
    });
  });

  group('Transaction History Filtering & Shift Security Tests', () {
    test('Transaction history filters by date matching', () {
      final now = DateTime.now();
      final todayTrx = PosTransaction(
        invoiceNo: 'POS-20261108-001',
        dateTime: now,
        totalAmount: 45000,
        cashPaid: 50000,
        changeDue: 5000,
        paymentMethod: 'Tunai',
        customerName: 'Budi',
        items: [],
      );

      final yesterday = now.subtract(const Duration(days: 1));
      final yesterdayTrx = PosTransaction(
        invoiceNo: 'POS-20261107-002',
        dateTime: yesterday,
        totalAmount: 75000,
        cashPaid: 75000,
        changeDue: 0,
        paymentMethod: 'QRIS',
        customerName: 'Siti',
        items: [],
      );

      final allList = [todayTrx, yesterdayTrx];

      // Filter Hari Ini
      final filteredToday = allList.where((t) =>
        t.dateTime.year == now.year &&
        t.dateTime.month == now.month &&
        t.dateTime.day == now.day
      ).toList();

      expect(filteredToday.length, equals(1));
      expect(filteredToday.first.invoiceNo, equals('POS-20261108-001'));

      // Filter Kemarin
      final filteredYesterday = allList.where((t) =>
        t.dateTime.year == yesterday.year &&
        t.dateTime.month == yesterday.month &&
        t.dateTime.day == yesterday.day
      ).toList();

      expect(filteredYesterday.length, equals(1));
      expect(filteredYesterday.first.invoiceNo, equals('POS-20261107-002'));
    });

    test('Transaction history filters by Invoice Number and Customer Name query', () {
      final trxs = [
        PosTransaction(
          invoiceNo: 'POS-20261108-1001',
          dateTime: DateTime.now(),
          totalAmount: 25000,
          cashPaid: 25000,
          changeDue: 0,
          customerName: 'Pak Joko Mart',
          paymentMethod: 'Tunai',
          items: [],
        ),
        PosTransaction(
          invoiceNo: 'POS-20261108-1002',
          dateTime: DateTime.now(),
          totalAmount: 60000,
          cashPaid: 100000,
          changeDue: 40000,
          customerName: 'Bu Dewi Warung',
          paymentMethod: 'Tunai',
          items: [],
        ),
      ];

      // Cari nomor nota '1001'
      final matchInvoice = trxs.where((t) =>
        t.invoiceNo.toLowerCase().contains('1001') ||
        t.customerName.toLowerCase().contains('1001')
      ).toList();
      expect(matchInvoice.length, equals(1));
      expect(matchInvoice.first.customerName, equals('Pak Joko Mart'));

      // Cari nama pelanggan 'Dewi'
      final matchCustomer = trxs.where((t) =>
        t.invoiceNo.toLowerCase().contains('dewi') ||
        t.customerName.toLowerCase().contains('dewi')
      ).toList();
      expect(matchCustomer.length, equals(1));
      expect(matchCustomer.first.invoiceNo, equals('POS-20261108-1002'));
    });

    test('Shift enforcement correctly verifies active shift status', () {
      bool isShiftOpen(PosShift? s) => s != null && s.isOpen;
      expect(isShiftOpen(null), isFalse);

      final closedShift = PosShift(
        id: 1,
        cashierName: 'Kasir',
        openedAt: DateTime.now().subtract(const Duration(hours: 4)),
        closedAt: DateTime.now(),
        startingCash: 100000,
        status: 'CLOSED',
      );
      expect(closedShift.isOpen, isFalse);

      final openShift = PosShift(
        id: 2,
        cashierName: 'Kasir Utama',
        openedAt: DateTime.now(),
        startingCash: 100000,
        status: 'OPEN',
      );
      expect(openShift.isOpen, isTrue);
    });
  });


  group('POS Barcode Scanner & Shift Closing Receipt Consistency Tests', () {
    test('Anti-Double Scan barcode lock pattern prevents uncontrolled increment', () {
      String? lockedBarcode;
      int scanCount = 0;

      void onBarcodeDetected(String code) {
        if (lockedBarcode == code) {
          // Barcode locked - prevent rapid increment
          return;
        }
        lockedBarcode = code;
        scanCount++;
      }

      // First detection
      onBarcodeDetected('8991234567890');
      expect(scanCount, equals(1));
      expect(lockedBarcode, equals('8991234567890'));

      // Continuous camera frames on same barcode (camera held for 3 seconds)
      for (int i = 0; i < 30; i++) {
        onBarcodeDetected('8991234567890');
      }
      expect(scanCount, equals(1)); // Still exactly 1!

      // Scan different barcode
      onBarcodeDetected('8999999999999');
      expect(scanCount, equals(2));
      expect(lockedBarcode, equals('8999999999999'));

      // Rescan unlocked barcode
      lockedBarcode = null; // simulate unlock / rescan action
      onBarcodeDetected('8991234567890');
      expect(scanCount, equals(3));
    });

    test('PrinterService shift receipt includes cash flow details when flows exist', () {
      final shift = PosShift(
        id: 10,
        cashierName: 'admin',
        openedAt: DateTime(2026, 11, 11, 5, 15),
        closedAt: DateTime(2026, 11, 12, 7, 9),
        startingCash: 100000,
        totalCashSales: 156000,
        totalQrisSales: 17000,
        totalDebtSales: 0,
        totalCashIn: 21000,
        totalCashOut: 0,
        actualCash: 256000,
        cashDifference: 0,
        totalTransactions: 3,
        status: 'CLOSED',
      );

      final flows = [
        PosCashFlow(
          id: 1,
          shiftId: 10,
          type: 'IN',
          amount: 21000,
          category: 'Pelunasan Kasbon',
          note: 'Cicilan/Pelunasan kasbon nota POS-20261108-094007 (Agus)',
          cashierName: 'admin',
          createdAt: DateTime.now(),
        ),
      ];

      final bytes = PrinterService.instance.generateShiftReceiptBytes(
        shift,
        flows,
        storeName: 'IPAY',
      );

      expect(bytes, isNotEmpty);
      final receiptString = String.fromCharCodes(bytes);
      expect(receiptString.contains('Rincian Kas Masuk / Keluar'), isTrue);
      expect(receiptString.contains('Pelunasan Kasbon'), isTrue);
      expect(receiptString.contains('Agus'), isTrue);
    });

    test('PosWhatsappService includes cash flow details in shift report text', () {
      final shift = PosShift(
        id: 10,
        cashierName: 'admin',
        openedAt: DateTime(2026, 11, 11, 5, 15),
        closedAt: DateTime(2026, 11, 12, 7, 9),
        startingCash: 100000,
        totalCashSales: 156000,
        totalQrisSales: 17000,
        totalDebtSales: 0,
        totalCashIn: 21000,
        totalCashOut: 0,
        actualCash: 256000,
        cashDifference: 0,
        totalTransactions: 3,
        status: 'CLOSED',
      );

      final flows = [
        PosCashFlow(
          id: 1,
          shiftId: 10,
          type: 'IN',
          amount: 21000,
          category: 'Pelunasan Kasbon',
          note: 'Cicilan/Pelunasan kasbon nota POS-20261108-094007 (Agus)',
          cashierName: 'admin',
          createdAt: DateTime.now(),
        ),
      ];

      final waText = PosWhatsappService.instance.generateShiftReportText(
        shift: shift,
        cashFlows: flows,
        storeName: 'IPAY',
      );

      expect(waText.contains('RINCIAN KAS MASUK / KELUAR'), isTrue);
      expect(waText.contains('Pelunasan Kasbon'), isTrue);
      expect(waText.contains('Agus'), isTrue);
      expect(waText.contains('21.000'), isTrue);
    });
  });

  group('Consignment Audit, Shift Integration & Stock Movements Tests', () {
    test('ConsignmentSummary correctly computes remaining due, status, and zero active debt on full payment', () {
      final summaryUnpaid = ConsignmentSummary(
        penitip: 'Bu Siti',
        variantCount: 2,
        totalStock: 10,
        totalSoldQty: 10,
        totalGross: 150000,
        totalDueToPenitip: 120000,
        storeFee: 30000,
        totalSettled: 0,
      );

      expect(summaryUnpaid.remainingDue, equals(120000.0));
      expect(summaryUnpaid.paymentStatus, equals('BELUM DIBAYAR'));
      expect(summaryUnpaid.isPaidOff, isFalse);

      final summaryPartial = ConsignmentSummary(
        penitip: 'Bu Siti',
        variantCount: 2,
        totalStock: 10,
        totalSoldQty: 10,
        totalGross: 150000,
        totalDueToPenitip: 120000,
        storeFee: 30000,
        totalSettled: 60000,
      );

      expect(summaryPartial.remainingDue, equals(60000.0));
      expect(summaryPartial.paymentStatus, equals('DIBAYAR SEBAGIAN'));
      expect(summaryPartial.isPaidOff, isFalse);

      final summaryPaid = ConsignmentSummary(
        penitip: 'Bu Siti',
        variantCount: 2,
        totalStock: 10,
        totalSoldQty: 10,
        totalGross: 150000,
        totalDueToPenitip: 120000,
        storeFee: 30000,
        totalSettled: 120000,
      );

      expect(summaryPaid.remainingDue, equals(0.0));
      expect(summaryPaid.paymentStatus, equals('LUNAS'));
      expect(summaryPaid.isPaidOff, isTrue);
    });

    test('PosConsignmentPayment serialization toMap and fromMap preserves audit trail', () {
      final now = DateTime(2026, 11, 14, 10, 30);
      final payment = PosConsignmentPayment(
        id: 1,
        paymentNo: 'PAY-CONS-1001',
        penitip: 'Pak Joko',
        totalDueBefore: 120000,
        amountPaid: 60000,
        remainingDue: 60000,
        paymentStatus: 'DIBAYAR SEBAGIAN',
        paymentMethod: 'Tunai',
        shiftId: 5,
        cashierName: 'admin',
        note: 'Cicilan 1 penjualan roti',
        createdAt: now,
      );

      final map = payment.toMap();
      expect(map['payment_no'], equals('PAY-CONS-1001'));
      expect(map['penitip'], equals('Pak Joko'));
      expect(map['total_due_before'], equals(120000.0));
      expect(map['amount_paid'], equals(60000.0));
      expect(map['remaining_due'], equals(60000.0));
      expect(map['payment_status'], equals('DIBAYAR SEBAGIAN'));
      expect(map['payment_method'], equals('Tunai'));
      expect(map['shift_id'], equals(5));
      expect(map['cashier_name'], equals('admin'));

      final from = PosConsignmentPayment.fromMap(map);
      expect(from.id, equals(1));
      expect(from.paymentNo, equals('PAY-CONS-1001'));
      expect(from.penitip, equals('Pak Joko'));
      expect(from.amountPaid, equals(60000.0));
      expect(from.remainingDue, equals(60000.0));
      expect(from.paymentStatus, equals('DIBAYAR SEBAGIAN'));
    });

    test('PosStockMovement serialization tracks batch receipt and inventory movement accurately', () {
      final now = DateTime(2026, 11, 14, 11, 00);
      final movement = PosStockMovement(
        id: 10,
        productId: 25,
        productName: 'Roti Bakar Keju',
        penitip: 'Pak Joko',
        movementType: 'IN_CONSIGNMENT',
        qty: 15,
        beforeStock: 2,
        afterStock: 17,
        refNumber: 'SJ-2026-001',
        operatorName: 'Budi',
        note: 'Penerimaan batch sore',
        createdAt: now,
      );

      final map = movement.toMap();
      expect(map['product_id'], equals(25));
      expect(map['penitip'], equals('Pak Joko'));
      expect(map['movement_type'], equals('IN_CONSIGNMENT'));
      expect(map['qty'], equals(15));
      expect(map['before_stock'], equals(2));
      expect(map['after_stock'], equals(17));
      expect(map['ref_number'], equals('SJ-2026-001'));
      expect(map['operator_name'], equals('Budi'));

      final from = PosStockMovement.fromMap(map);
      expect(from.id, equals(10));
      expect(from.productId, equals(25));
      expect(from.qty, equals(15));
      expect(from.afterStock, equals(17));
    });

    test('Shift Expected Cash calculation properly deducts consignment cash payout without reducing sales omset', () {
      final shift = PosShift(
        id: 1,
        cashierName: 'admin',
        openedAt: DateTime(2026, 11, 14, 8, 00),
        startingCash: 200000,
        totalCashSales: 500000,
        totalQrisSales: 100000,
        totalDebtSales: 0,
        totalCashIn: 0,
        totalCashOut: 170000, // 50.000 operasional + 120.000 konsinyasi
        actualCash: 530000,
        cashDifference: 0,
        totalTransactions: 5,
        status: 'CLOSED',
      );

      // Rumus: Kas akhir diharapkan = Kas awal (200.000) + Penjualan Tunai (500.000) - Kas Keluar (170.000) = 530.000
      expect(shift.calculatedExpectedCash, equals(530000.0));
      expect(shift.cashDifference, equals(0.0));
      expect(shift.totalSales, equals(600000.0)); // Omset total penjualan tidak terpotong
    });

    test('AppConfig appVersion is updated to 2.3.7 matching pubspec.yaml', () {
      expect(AppConfig.appVersion, equals('2.3.7'));
    });

    test('NotificationTapAction parses app_update and deep-link payloads accurately', () {
      final updateTap = NotificationTapAction.fromMap({
        'link': '/download/apk',
        'title': 'Pembaruan Aplikasi IPAY v2.3.4',
        'big_text': 'Fitur push notification kini aktif.',
        'type': 'update',
      });
      expect(updateTap.action, equals('app_update'));
      expect(updateTap.link, equals('/download/apk'));
      expect(updateTap.body, equals('Fitur push notification kini aktif.'));

      final trxTap = NotificationTapAction.fromMap({
        'action': 'open_url',
        'link': '/riwayat',
        'title': 'Transaksi Sukses',
        'body': 'Telkomsel 50K berhasil',
        'type': 'transaction',
      });
      expect(trxTap.action, equals('open_url'));
      expect(trxTap.link, equals('/riwayat'));

      expect(IpayNotificationChannels.resolve('ipay_transactions').id, equals('ipay_transactions'));
      expect(IpayNotificationChannels.resolve('ipay_updates').id, equals('ipay_updates'));
      expect(IpayNotificationChannels.resolve('unknown_channel').id, equals('ipay_general'));
    });
  });

  group('POS Keyboard-First & Barcode Wedge Hardware Scanner Tests', () {
    test('PosKeyboardHandler contains required shortcut categories and definitions', () {
      expect(PosKeyboardHandler.categories.isNotEmpty, isTrue);
      final titles = PosKeyboardHandler.categories.map((c) => c.title).toList();
      expect(titles.contains('Navigasi Global'), isTrue);
      expect(titles.contains('Operasional Kasir & Keranjang'), isTrue);
      expect(titles.contains('Pembayaran & Checkout'), isTrue);
      expect(titles.contains('Hardware & Shift Kasir'), isTrue);

      final allKeys = PosKeyboardHandler.categories
          .expand((c) => c.shortcuts)
          .expand((s) => s.keys)
          .toList();
      expect(allKeys.contains('F1'), isTrue);
      expect(allKeys.contains('F2'), isTrue);
      expect(allKeys.contains('F5'), isTrue);
      expect(allKeys.contains('F8'), isTrue);
      expect(allKeys.contains('F9'), isTrue);
      expect(allKeys.contains('Ctrl'), isTrue);
    });

    test('PosKeyboardHandler scanner wedge extracts barcode on rapid keystrokes ending with Enter', () {
      final handler = PosKeyboardHandler();

      // Simulate rapid keystrokes for barcode "8992753123456"
      const sampleBarcode = '8992753123456';
      String? result;

      for (int i = 0; i < sampleBarcode.length; i++) {
        final char = sampleBarcode[i];
        final event = KeyDownEvent(
          physicalKey: PhysicalKeyboardKey.digit0,
          logicalKey: LogicalKeyboardKey.digit0,
          character: char,
          timeStamp: Duration(milliseconds: i * 15),
        );
        result = handler.processScannerKeystroke(event);
        expect(result, isNull);
      }

      // Scanner sends Enter key at the end
      final enterEvent = KeyDownEvent(
        physicalKey: PhysicalKeyboardKey.enter,
        logicalKey: LogicalKeyboardKey.enter,
        timeStamp: Duration(milliseconds: sampleBarcode.length * 15 + 10),
      );
      result = handler.processScannerKeystroke(enterEvent);
      expect(result, equals(sampleBarcode));
    });

    test('PosKeyboardHandler scanner wedge ignores short strings (< 3 chars)', () {
      final handler = PosKeyboardHandler();

      handler.processScannerKeystroke(const KeyDownEvent(
        physicalKey: PhysicalKeyboardKey.keyA,
        logicalKey: LogicalKeyboardKey.keyA,
        character: 'A',
        timeStamp: Duration(milliseconds: 0),
      ));
      handler.processScannerKeystroke(const KeyDownEvent(
        physicalKey: PhysicalKeyboardKey.keyB,
        logicalKey: LogicalKeyboardKey.keyB,
        character: 'B',
        timeStamp: Duration(milliseconds: 15),
      ));

      final res = handler.processScannerKeystroke(const KeyDownEvent(
        physicalKey: PhysicalKeyboardKey.enter,
        logicalKey: LogicalKeyboardKey.enter,
        timeStamp: Duration(milliseconds: 30),
      ));
      expect(res, isNull);
    });

    test('PrinterService openCashDrawer method is defined and callable', () async {
      expect(PrinterService.instance.openCashDrawer, isNotNull);
    });
  });

  group('POS Responsive UI & In-Card Stepper Architecture Tests', () {
    test('PosProvider In-Card Stepper integration (getProductCartQty, updateProductQty, setProductCartQty)', () {
      final pos = PosProvider();
      final p1 = PosProduct(
        kode: 'TST-001',
        nama: 'Produk Uji Stepper',
        hargaJual: 15000,
        hargaDasar: 10000,
        stok: 10,
        unit: 'pcs',
        kategori: 'Makanan',
      );

      // 1. Initial state: not in cart
      expect(pos.getProductCartQty(p1), equals(0));

      // 2. Add via stepper [+]
      final ok1 = pos.updateProductQty(p1, 1);
      expect(ok1, isTrue);
      expect(pos.getProductCartQty(p1), equals(1));
      expect(pos.cart.length, equals(1));

      // 3. Increment again
      final ok2 = pos.updateProductQty(p1, 1);
      expect(ok2, isTrue);
      expect(pos.getProductCartQty(p1), equals(2));

      // 4. Set direct target qty via manual input dialog
      final ok3 = pos.setProductCartQty(p1, 5);
      expect(ok3, isTrue);
      expect(pos.getProductCartQty(p1), equals(5));

      // 5. Exceed stock limit (stok: 10)
      final okStock = pos.setProductCartQty(p1, 15);
      expect(okStock, isFalse);
      expect(pos.errorMessage, contains('Maksimal stok'));

      // 6. Decrement down to 0 removes from cart
      pos.updateProductQty(p1, -5);
      expect(pos.getProductCartQty(p1), equals(0));
      expect(pos.cart.isEmpty, isTrue);
    });

    test('PosCartItem isPriceModified accurately flags custom modified prices', () {
      final p = PosProduct(
        kode: 'TST-002',
        nama: 'Produk Diskon Dinamis',
        hargaJual: 20000,
        hargaDasar: 15000,
        stok: 5,
        unit: 'pcs',
        kategori: 'Minuman',
      );

      final itemNormal = PosCartItem(product: p, qty: 1);
      expect(itemNormal.isPriceModified, isFalse);

      final itemDiscount = PosCartItem(product: p, qty: 1, customPrice: 18000);
      expect(itemDiscount.isPriceModified, isTrue);
      expect(itemDiscount.discountAmount, equals(2000.0));
    });
  });

  group('POS Multi-Satuan (Tiered Multi-Unit) & Stock Deduction Tests', () {
    test('PosProductUnit toMap and fromMap serialization', () {
      final unit = PosProductUnit(
        unitName: 'Dus',
        conversionFactor: 24,
        hargaDasar: 240000,
        hargaJual: 300000,
        barcode: '8991234567890',
        isBaseUnit: false,
      );

      final map = unit.toMap();
      expect(map['unit_name'], equals('Dus'));
      expect(map['conversion_factor'], equals(24));
      expect(map['harga_dasar'], equals(240000.0));
      expect(map['harga_jual'], equals(300000.0));
      expect(map['barcode'], equals('8991234567890'));
      expect(map['is_base_unit'], equals(0));

      final restored = PosProductUnit.fromMap(map);
      expect(restored.unitName, equals('Dus'));
      expect(restored.conversionFactor, equals(24));
      expect(restored.hargaDasar, equals(240000.0));
      expect(restored.hargaJual, equals(300000.0));
      expect(restored.isBaseUnit, isFalse);
    });

    test('PosProduct multi-unit serialization with multiple tiers (Dus -> Slop -> Bungkus -> Batang)', () {
      final product = PosProduct(
        kode: 'ROK-001',
        nama: 'Rokok Surya 12',
        hargaDasar: 1500,
        hargaJual: 2000,
        stok: 10000,
        unit: 'Batang',
        multiUnits: const [
          PosProductUnit(unitName: 'Batang', conversionFactor: 1, hargaDasar: 1500, hargaJual: 2000, isBaseUnit: true),
          PosProductUnit(unitName: 'Bungkus', conversionFactor: 12, hargaDasar: 18000, hargaJual: 23000),
          PosProductUnit(unitName: 'Slop', conversionFactor: 144, hargaDasar: 215000, hargaJual: 270000),
          PosProductUnit(unitName: 'Dus', conversionFactor: 3456, hargaDasar: 5150000, hargaJual: 6400000),
        ],
      );

      expect(product.hasMultiUnit, isTrue);
      expect(product.multiUnits.length, equals(4));

      final map = product.toMap();
      expect(map['has_multi_unit'], equals(1));
      expect(map['multi_units_json'], isNotNull);

      final restored = PosProduct.fromMap(map);
      expect(restored.hasMultiUnit, isTrue);
      expect(restored.multiUnits.length, equals(4));
      expect(restored.multiUnits[0].unitName, equals('Batang'));
      expect(restored.multiUnits[1].conversionFactor, equals(12));
      expect(restored.multiUnits[2].conversionFactor, equals(144));
      expect(restored.multiUnits[3].conversionFactor, equals(3456));
    });

    test('PosCartItem unit switching and stock deduction calculations', () {
      const unitBatang = PosProductUnit(unitName: 'Batang', conversionFactor: 1, hargaDasar: 1500, hargaJual: 2000, isBaseUnit: true);
      const unitBungkus = PosProductUnit(unitName: 'Bungkus', conversionFactor: 12, hargaDasar: 18000, hargaJual: 23000);
      const unitSlop = PosProductUnit(unitName: 'Slop', conversionFactor: 144, hargaDasar: 215000, hargaJual: 270000);
      const unitDus = PosProductUnit(unitName: 'Dus', conversionFactor: 3456, hargaDasar: 5150000, hargaJual: 6400000);

      final product = PosProduct(
        kode: 'ROK-001',
        nama: 'Rokok Surya 12',
        hargaDasar: 1500,
        hargaJual: 2000,
        stok: 10000,
        unit: 'Batang',
        multiUnits: const [unitBatang, unitBungkus, unitSlop, unitDus],
      );

      // 1. Initial cart item with default base unit
      final item = PosCartItem(product: product, qty: 2);
      expect(item.activeUnitName, equals('Batang'));
      expect(item.unitMultiplier, equals(1));
      expect(item.actualPrice, equals(2000.0));
      expect(item.subtotal, equals(4000.0));
      expect(item.totalBaseQtyDeduction, equals(2));

      // 2. Cycle to next unit -> Bungkus (isi 12)
      item.cycleNextUnit();
      expect(item.activeUnitName, equals('Bungkus'));
      expect(item.unitMultiplier, equals(12));
      expect(item.actualPrice, equals(23000.0));
      expect(item.subtotal, equals(46000.0));
      expect(item.totalBaseQtyDeduction, equals(24)); // 2 bungkus * 12 batang

      // 3. Cycle to next unit -> Slop (isi 144)
      item.cycleNextUnit();
      expect(item.activeUnitName, equals('Slop'));
      expect(item.unitMultiplier, equals(144));
      expect(item.actualPrice, equals(270000.0));
      expect(item.subtotal, equals(540000.0));
      expect(item.totalBaseQtyDeduction, equals(288)); // 2 slop * 144 batang

      // 4. Cycle to next unit -> Dus (isi 3456)
      item.cycleNextUnit();
      expect(item.activeUnitName, equals('Dus'));
      expect(item.unitMultiplier, equals(3456));
      expect(item.actualPrice, equals(6400000.0));
      expect(item.subtotal, equals(12800000.0));
      expect(item.totalBaseQtyDeduction, equals(6912)); // 2 dus * 3456 batang

      // 5. Cycling Dus wraps back to Batang
      item.cycleNextUnit();
      expect(item.activeUnitName, equals('Batang'));
      expect(item.unitMultiplier, equals(1));
      expect(item.totalBaseQtyDeduction, equals(2));
    });

    test('PosProvider cycleCartItemUnit and setCartItemUnit properly updates cart and subtotal', () {
      final pos = PosProvider();
      const unitBatang = PosProductUnit(unitName: 'Batang', conversionFactor: 1, hargaDasar: 1500, hargaJual: 2000, isBaseUnit: true);
      const unitBungkus = PosProductUnit(unitName: 'Bungkus', conversionFactor: 12, hargaDasar: 18000, hargaJual: 23000);

      final product = PosProduct(
        kode: 'ROK-001',
        nama: 'Rokok Surya 12',
        hargaDasar: 1500,
        hargaJual: 2000,
        stok: 1000,
        unit: 'Batang',
        multiUnits: const [unitBatang, unitBungkus],
      );

      pos.addToCart(product);
      pos.updateProductQty(product, 2);
      expect(pos.cart.length, equals(1));
      expect(pos.cart[0].activeUnitName, equals('Batang'));
      expect(pos.cartTotal, equals(6000.0)); // 3 * 2.000

      // Cycle unit at index 0
      pos.cycleCartItemUnit(0);
      expect(pos.cart[0].activeUnitName, equals('Bungkus'));
      expect(pos.cart[0].unitMultiplier, equals(12));
      expect(pos.cartTotal, equals(69000.0)); // 3 * 23.000

      // Explicit set back to Batang
      pos.setCartItemUnit(0, unitBatang);
      expect(pos.cart[0].activeUnitName, equals('Batang'));
      expect(pos.cartTotal, equals(6000.0));
    });

    test('PosProvider parseMultiplierQuery and multiplier search functionality', () {
      final res1 = PosProvider.parseMultiplierQuery('5*minyak');
      expect(res1.qty, equals(5));
      expect(res1.cleanQuery, equals('minyak'));
      expect(res1.hasMultiplier, isTrue);

      final res2 = PosProvider.parseMultiplierQuery('10* indomie goreng ');
      expect(res2.qty, equals(10));
      expect(res2.cleanQuery, equals('indomie goreng'));
      expect(res2.hasMultiplier, isTrue);

      final res3 = PosProvider.parseMultiplierQuery('gor');
      expect(res3.qty, equals(1));
      expect(res3.cleanQuery, equals('gor'));
      expect(res3.hasMultiplier, isFalse);

      final res4 = PosProvider.parseMultiplierQuery('0*teh');
      expect(res4.qty, equals(1));
      expect(res4.cleanQuery, equals('teh'));
      expect(res4.hasMultiplier, isTrue);

      final pos = PosProvider();
      final p1 = PosProduct(kode: 'MYK-01', nama: 'Minyak Goreng 1L', hargaDasar: 14000, hargaJual: 16000, stok: 50, unit: 'Pcs');
      final p2 = PosProduct(kode: 'MYK-02', nama: 'Minyak Goreng 2L', hargaDasar: 28000, hargaJual: 32000, stok: 30, unit: 'Pcs');
      final p3 = PosProduct(kode: 'BRS-01', nama: 'Beras Ramos 5kg', hargaDasar: 60000, hargaJual: 68000, stok: 20, unit: 'Karung');
      pos.setMockProducts([p1, p2, p3]);

      pos.search('5*gor');
      expect(pos.hasSearchMultiplier, isTrue);
      expect(pos.searchMultiplierQty, equals(5));
      expect(pos.searchCleanQuery, equals('gor'));
      expect(pos.filteredProducts.length, equals(2));
      expect(pos.filteredProducts.map((p) => p.kode), containsAll(['MYK-01', 'MYK-02']));
    });

    test('PosProvider addToCart with dynamic qty, unit, and stock deduction validation', () {
      final pos = PosProvider();
      const unitBungkus = PosProductUnit(unitName: 'Bungkus', conversionFactor: 1, hargaDasar: 2500, hargaJual: 3000, isBaseUnit: true);
      const unitDus = PosProductUnit(unitName: 'Dus', conversionFactor: 40, hargaDasar: 95000, hargaJual: 115000);

      final product = PosProduct(
        kode: 'MIE-01',
        nama: 'Indomie Goreng',
        hargaDasar: 2500,
        hargaJual: 3000,
        stok: 100, // hanya muat 2 dus (80 bungkus)
        unit: 'Bungkus',
        multiUnits: const [unitBungkus, unitDus],
      );
      pos.setMockProducts([product]);

      // 1. Tambah 2 Dus (butuh 80 bungkus dari stok 100) -> Sukses
      final ok1 = pos.addToCart(product, qty: 2, unit: unitDus);
      expect(ok1, isTrue);
      expect(pos.cart.length, equals(1));
      expect(pos.cart[0].qty, equals(2));
      expect(pos.cart[0].activeUnitName, equals('Dus'));
      expect(pos.cart[0].totalBaseQtyDeduction, equals(80));

      // 2. Tambah lagi 1 Dus (total 3 dus = 120 bungkus > stok 100) -> Gagal stok tidak cukup
      final ok2 = pos.addToCart(product, qty: 1, unit: unitDus);
      expect(ok2, isFalse);
      expect(pos.errorMessage, contains('tidak mencukupi'));
      expect(pos.cart[0].qty, equals(2)); // tetap 2

      // 3. Tambah 10 Bungkus (total 80 + 10 = 90 bungkus <= 100) -> Sukses (sebagai baris satuan Bungkus terpisah)
      final ok3 = pos.addToCart(product, qty: 10, unit: unitBungkus);
      expect(ok3, isTrue);
      expect(pos.cart.length, equals(2));
      expect(pos.cart[1].qty, equals(10));
      expect(pos.cart[1].activeUnitName, equals('Bungkus'));
    });
  });
}
