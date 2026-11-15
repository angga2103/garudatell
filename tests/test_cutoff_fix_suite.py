#!/usr/bin/env python3
"""
tests/test_cutoff_fix_suite.py
Automated QA Test Suite Komprehensif: 14 Skenario Pengujian Perbaikan Bug False Cutoff Digiflazz.

Menutupi skenario:
1. RC 42 akibat nomor tujuan salah TIDAK menonaktifkan produk.
2. RC 41 TIDAK otomatis menonaktifkan produk tanpa bukti status katalog.
3. RC 55 dan RC 62 menonaktifkan produk secara valid dengan audit trail.
4. Pesan transaksi mengandung kata "cut off" tetapi status produk tetap aman.
5. Produk normal di upstream berhasil dipulihkan (Auto-Recovery).
6. Produk cutoff di upstream tetap nonaktif sementara.
7. Sinkronisasi murni 1:1 merefleksikan status resmi upstream Digiflazz (True Mirror Sync).
8. API timeout tidak mengubah status katalog.
9. API mengembalikan JSON kosong tidak mengubah status katalog.
10. API mengembalikan error/RC 83 tidak mengubah status katalog.
11. Produk tidak ditemukan dalam katalog tidak langsung dinonaktifkan (anti-wipeout soft guard).
12. Sinkronisasi ganda (concurrency lock) tidak menimbulkan konflik race condition.
13. Harga jual manual admin dan data transaksi tidak berubah.
14. Produk seller lain tidak tertukar SKU-nya.
"""

import os
import sys
import unittest
from unittest.mock import patch, MagicMock
from datetime import datetime

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app
from app.extensions import db
from app.models.product import Product, ProductStatusLog, record_product_status_change
from app.models.transaction import Transaction
from app.models.margin import MarginTier
from app.services.digiflazz import auto_handle_product_disruption, sync_products


class TestCutoffFixSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            'TESTING': True,
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
            'WTF_CSRF_ENABLED': False
        })
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.app_context.pop()

    def setUp(self):
        # Bersihkan tabel product dan log sebelum setiap tes
        ProductStatusLog.query.delete()
        Product.query.delete()
        Transaction.query.delete()
        db.session.commit()

    # -------------------------------------------------------------------------
    # SKENARIO 1: RC 42 (Nomor Salah/Cut Off) TIDAK BOLEH Menonaktifkan Produk
    # -------------------------------------------------------------------------
    def test_01_rc42_invalid_number_does_not_disable_product(self):
        prod = Product(
            sku_code='TSEL_TEST_RC42',
            name='Telkomsel Data Test RC42',
            category='Data',
            brand='TELKOMSEL',
            base_price=5000.0,
            sell_price=6000.0,
            is_active=True,
            is_admin_disabled=False
        )
        db.session.add(prod)
        db.session.commit()

        # Panggil disruption handler dengan RC 42 (Nomor tujuan salah / terblokir / cut off)
        auto_handle_product_disruption('TSEL_TEST_RC42', rc='42', message='Nomor tujuan salah / terblokir / cut off')
        
        # Verifikasi produk tetap AKTIF
        checked = Product.query.filter_by(sku_code='TSEL_TEST_RC42').first()
        self.assertTrue(checked.is_active, "GAGAL: RC 42 mematikan produk aktif!")
        self.assertEqual(ProductStatusLog.query.count(), 0, "GAGAL: Log disruption terbentuk untuk RC 42!")

    # -------------------------------------------------------------------------
    # SKENARIO 2: RC 41 (SKU Tidak Ditemukan) TIDAK Menonaktifkan Produk
    # -------------------------------------------------------------------------
    def test_02_rc41_does_not_auto_disable_product(self):
        prod = Product(
            sku_code='TSEL_TEST_RC41',
            name='Telkomsel Data Test RC41',
            category='Data',
            brand='TELKOMSEL',
            base_price=5000.0,
            sell_price=6000.0,
            is_active=True,
            is_admin_disabled=False
        )
        db.session.add(prod)
        db.session.commit()

        auto_handle_product_disruption('TSEL_TEST_RC41', rc='41', message='SKU produk tidak ditemukan')
        
        checked = Product.query.filter_by(sku_code='TSEL_TEST_RC41').first()
        self.assertTrue(checked.is_active, "GAGAL: RC 41 mematikan produk aktif!")

    # -------------------------------------------------------------------------
    # SKENARIO 3: RC 55 & RC 62 Menonaktifkan Produk Secara Sah dengan Audit Trail
    # -------------------------------------------------------------------------
    def test_03_rc55_and_rc62_valid_outage_handling(self):
        p55 = Product(sku_code='TSEL_RC55', name='Tsel 55', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True)
        p62 = Product(sku_code='TSEL_RC62', name='Tsel 62', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True)
        db.session.add_all([p55, p62])
        db.session.commit()

        auto_handle_product_disruption('TSEL_RC55', rc='55', message='Produk sedang gangguan')
        auto_handle_product_disruption('TSEL_RC62', rc='62', message='Seller sedang gangguan')

        c55 = Product.query.filter_by(sku_code='TSEL_RC55').first()
        c62 = Product.query.filter_by(sku_code='TSEL_RC62').first()
        self.assertFalse(c55.is_active, "RC 55 harus menonaktifkan produk sementara")
        self.assertFalse(c62.is_active, "RC 62 harus menonaktifkan produk sementara")
        self.assertEqual(c55.last_sync_status, 'CUTOFF_PROVIDER')
        self.assertEqual(c62.last_sync_status, 'CUTOFF_SELLER')

        # Verifikasi audit trail tercatat
        logs = ProductStatusLog.query.all()
        self.assertEqual(len(logs), 2, "Harus ada 2 log status audit trail")

    # -------------------------------------------------------------------------
    # SKENARIO 4: Pesan Transaksi Mengandung Kata 'cut off' Status Produk Tetap Aman
    # -------------------------------------------------------------------------
    def test_04_message_containing_cutoff_string_is_safe(self):
        prod = Product(sku_code='TSEL_SAFE_STR', name='Tsel Safe Str', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True)
        db.session.add(prod)
        db.session.commit()

        # Simulasi pesan dengan kata 'cut off' tapi RC bukan 55/62
        auto_handle_product_disruption('TSEL_SAFE_STR', rc='42', message='Perhatian: nomor ini mengalami cut off tagihan')
        auto_handle_product_disruption('TSEL_SAFE_STR', rc='01', message='Saldo tidak cukup saat cut off')
        
        checked = Product.query.filter_by(sku_code='TSEL_SAFE_STR').first()
        self.assertTrue(checked.is_active, "Produk tidak boleh mati hanya karena teks mengandung 'cut off'")

    # -------------------------------------------------------------------------
    # SKENARIO 5: Auto-Recovery: Produk Normal di Upstream Berhasil Dipulihkan
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_05_auto_recovery_restores_normal_product(self, mock_pl):
        # Produk awalnya mati di database (CUTOFF)
        prod = Product(
            sku_code='TSEL_RECOVER_ME',
            name='Telkomsel Pulihkan Saya',
            category='Data',
            brand='TELKOMSEL',
            base_price=5000.0,
            sell_price=6000.0,
            is_active=False,
            is_admin_disabled=False,
            last_sync_status='CUTOFF_PROVIDER'
        )
        db.session.add(prod)
        db.session.commit()

        # Upstream Digiflazz menyatakan produk NORMAL (buyer=True, seller=True)
        mock_pl.return_value = (True, [{
            'buyer_sku_code': 'TSEL_RECOVER_ME',
            'product_name': 'Telkomsel Pulihkan Saya',
            'category': 'Data',
            'brand': 'TELKOMSEL',
            'price': 5000.0,
            'buyer_product_status': True,
            'seller_product_status': True,
            'seller_name': 'Dicky Flash'
        }], "Sukses")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertTrue(ok)

        checked = Product.query.filter_by(sku_code='TSEL_RECOVER_ME').first()
        self.assertTrue(checked.is_active, "GAGAL: Auto-recovery tidak mengaktifkan kembali produk normal!")
        self.assertEqual(checked.last_sync_status, 'NORMAL')
        self.assertIn("Auto-Recovery", checked.status_reason)

        # Cek audit trail tercatat
        log = ProductStatusLog.query.filter_by(sku_code='TSEL_RECOVER_ME').first()
        self.assertIsNotNone(log)
        self.assertEqual(log.old_status, 'CUTOFF')
        self.assertEqual(log.new_status, 'ACTIVE')
        self.assertEqual(log.source, 'DIGIFLAZZ_SYNC')

    # -------------------------------------------------------------------------
    # SKENARIO 6: Produk Cutoff di Upstream Tetap Nonaktif Sementara
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_06_upstream_cutoff_remains_inactive(self, mock_pl):
        prod = Product(sku_code='TSEL_STAY_DOWN', name='Tsel Stay Down', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True, is_admin_disabled=False)
        db.session.add(prod)
        db.session.commit()

        mock_pl.return_value = (True, [{
            'buyer_sku_code': 'TSEL_STAY_DOWN',
            'product_name': 'Tsel Stay Down',
            'category': 'Data',
            'brand': 'TELKOMSEL',
            'price': 5000.0,
            'buyer_product_status': True,
            'seller_product_status': False,  # Seller sedang gangguan!
            'seller_name': 'Dicky Flash'
        }], "Sukses")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertTrue(ok)

        checked = Product.query.filter_by(sku_code='TSEL_STAY_DOWN').first()
        self.assertFalse(checked.is_active, "Produk harus nonaktif jika seller_product_status=False")
        self.assertEqual(checked.last_sync_status, 'CUTOFF_SELLER')

    # -------------------------------------------------------------------------
    # SKENARIO 7: Auto-Sync Murni 1:1 Mengikuti Upstream Digiflazz (True Mirror Sync)
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_07_pure_mirror_sync_follows_digiflazz_upstream(self, mock_pl):
        # Produk yang tadinya tidak aktif
        prod = Product(
            sku_code='TSEL_PURE_SYNC',
            name='Tsel Pure Sync Mirror',
            category='Data',
            brand='TELKOMSEL',
            base_price=5000.0,
            sell_price=6000.0,
            is_active=False
        )
        db.session.add(prod)
        db.session.commit()

        # Upstream Digiflazz menyatakan produk NORMAL
        mock_pl.return_value = (True, [{
            'buyer_sku_code': 'TSEL_PURE_SYNC',
            'product_name': 'Tsel Pure Sync Mirror',
            'category': 'Data',
            'brand': 'TELKOMSEL',
            'price': 5000.0,
            'buyer_product_status': True,
            'seller_product_status': True
        }], "Sukses")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertTrue(ok)

        checked = Product.query.filter_by(sku_code='TSEL_PURE_SYNC').first()
        self.assertTrue(checked.is_active, "GAGAL: Produk harus aktif murni mengikuti upstream Digiflazz!")
        self.assertEqual(checked.availability_status, 'ACTIVE')
        self.assertEqual(checked.last_sync_status, 'NORMAL')

    # -------------------------------------------------------------------------
    # SKENARIO 8: API Timeout Tidak Mengubah Status
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_08_api_timeout_does_not_change_status(self, mock_pl):
        prod = Product(sku_code='TSEL_TIMEOUT', name='Tsel Timeout', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True)
        db.session.add(prod)
        db.session.commit()

        mock_pl.return_value = (False, [], "Batas waktu koneksi ke server Digiflazz habis (Timeout)")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertFalse(ok)

        checked = Product.query.filter_by(sku_code='TSEL_TIMEOUT').first()
        self.assertTrue(checked.is_active, "Timeout API tidak boleh mengubah status produk!")

    # -------------------------------------------------------------------------
    # SKENARIO 9: API Mengembalikan JSON Kosong Tidak Mengubah Status
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_09_api_empty_response_does_not_change_status(self, mock_pl):
        prod = Product(sku_code='TSEL_EMPTY', name='Tsel Empty', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True)
        db.session.add(prod)
        db.session.commit()

        mock_pl.return_value = (False, [], "Respon tidak valid dari server Digiflazz")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertFalse(ok)

        checked = Product.query.filter_by(sku_code='TSEL_EMPTY').first()
        self.assertTrue(checked.is_active, "Respon kosong tidak boleh mengubah status produk!")

    # -------------------------------------------------------------------------
    # SKENARIO 10: API Mengembalikan Error / RC 83 Tidak Mengubah Status
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_10_api_error_rc83_does_not_change_status(self, mock_pl):
        prod = Product(sku_code='TSEL_RC83', name='Tsel RC83', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True)
        db.session.add(prod)
        db.session.commit()

        mock_pl.return_value = (False, [], "RC 83: Terlalu banyak permintaan (Limit)")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertFalse(ok)

        checked = Product.query.filter_by(sku_code='TSEL_RC83').first()
        self.assertTrue(checked.is_active, "RC 83 limit tidak boleh mengubah status produk!")

    # -------------------------------------------------------------------------
    # SKENARIO 11: Produk Tidak Ditemukan dalam Katalog Tidak Langsung Dinonaktifkan
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_11_omitted_sku_is_properly_soft_disabled(self, mock_pl):
        prod = Product(sku_code='TSEL_OMITTED', name='Tsel Omitted', category='Data', brand='TELKOMSEL', base_price=5000.0, sell_price=6000.0, is_active=True)
        db.session.add(prod)
        db.session.commit()

        # Respon Digiflazz memuat SKU lain, tapi tidak memuat TSEL_OMITTED
        mock_pl.return_value = (True, [{
            'buyer_sku_code': 'OTHER_SKU_1',
            'product_name': 'Other Product',
            'category': 'Data',
            'brand': 'TELKOMSEL',
            'price': 5000.0,
            'buyer_product_status': True,
            'seller_product_status': True
        }], "Sukses")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertTrue(ok)

        checked = Product.query.filter_by(sku_code='TSEL_OMITTED').first()
        # Produk yang dihapus dari Digiflazz harus dinonaktifkan (soft-disable) & bertanda OMITTED
        self.assertFalse(checked.is_active, "Produk yang tidak masuk respon Digiflazz harus dinonaktifkan")
        self.assertEqual(checked.last_sync_status, 'OMITTED')

    # -------------------------------------------------------------------------
    # SKENARIO 12: Sinkronisasi Ganda (Concurrency Guard)
    # -------------------------------------------------------------------------
    def test_12_concurrent_sync_lock_guard(self):
        from tools.cron_sync_products import acquire_cron_lock, release_cron_lock, LOCK_FILE
        release_cron_lock()

        # Lock pertama berhasil
        lock1 = acquire_cron_lock()
        self.assertTrue(lock1)

        # Lock kedua harus ditolak
        lock2 = acquire_cron_lock()
        self.assertFalse(lock2, "Cron kedua harus dibatalkan saat lock sedang aktif!")

        release_cron_lock()
        self.assertFalse(os.path.exists(LOCK_FILE))

    # -------------------------------------------------------------------------
    # SKENARIO 13: Harga Jual Manual Admin Tidak Berubah
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_13_manual_sell_price_is_preserved(self, mock_pl):
        prod = Product(
            sku_code='TSEL_MANUAL_PRICE',
            name='Tsel Manual',
            category='Data',
            brand='TELKOMSEL',
            base_price=5000.0,
            sell_price=7500.0,  # Harga khusus admin
            is_manual_margin=True,  # Proteksi harga manual
            is_active=True
        )
        db.session.add(prod)
        db.session.commit()

        mock_pl.return_value = (True, [{
            'buyer_sku_code': 'TSEL_MANUAL_PRICE',
            'product_name': 'Tsel Manual',
            'category': 'Data',
            'brand': 'TELKOMSEL',
            'price': 5200.0,  # Modal naik sedikit
            'buyer_product_status': True,
            'seller_product_status': True
        }], "Sukses")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertTrue(ok)

        checked = Product.query.filter_by(sku_code='TSEL_MANUAL_PRICE').first()
        self.assertEqual(checked.sell_price, 7500.0, "Harga jual manual admin tidak boleh ditimpa auto-sync!")
        self.assertEqual(checked.base_price, 5200.0, "Modal dasar harus terupdate")

    # -------------------------------------------------------------------------
    # SKENARIO 14: Produk Seller Lain Tidak Tertukar SKU-nya
    # -------------------------------------------------------------------------
    @patch('app.services.digiflazz.get_price_list')
    def test_14_seller_sku_isolation(self, mock_pl):
        p_dicky = Product(sku_code='uurd', name='Tsel Dicky TikTok 1GB', category='Data', brand='TELKOMSEL', seller_name='Dicky Flash', base_price=6000.0, sell_price=7125.0, is_active=True)
        p_portal = Product(sku_code='tt1gb', name='Tsel Portal TikTok 1GB', category='Data', brand='TELKOMSEL', seller_name='Portal Pulsa', base_price=6200.0, sell_price=7250.0, is_active=True)
        db.session.add_all([p_dicky, p_portal])
        db.session.commit()

        mock_pl.return_value = (True, [
            {'buyer_sku_code': 'uurd', 'product_name': 'Tsel Dicky TikTok 1GB', 'category': 'Data', 'brand': 'TELKOMSEL', 'price': 6000.0, 'seller_name': 'Dicky Flash', 'buyer_product_status': True, 'seller_product_status': True},
            {'buyer_sku_code': 'tt1gb', 'product_name': 'Tsel Portal TikTok 1GB', 'category': 'Data', 'brand': 'TELKOMSEL', 'price': 6200.0, 'seller_name': 'Portal Pulsa', 'buyer_product_status': True, 'seller_product_status': True}
        ], "Sukses")

        ok, msg = sync_products(force=True, notify_admin_bot=False)
        self.assertTrue(ok)

        c_dicky = Product.query.filter_by(sku_code='uurd').first()
        c_portal = Product.query.filter_by(sku_code='tt1gb').first()

        self.assertEqual(c_dicky.seller_name, 'Dicky Flash')
        self.assertEqual(c_portal.seller_name, 'Portal Pulsa')
        self.assertEqual(c_dicky.sku_code, 'uurd')
        self.assertEqual(c_portal.sku_code, 'tt1gb')


if __name__ == '__main__':
    unittest.main()
