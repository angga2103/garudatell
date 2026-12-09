"""
Verification Suite: On-Demand Upline Top-Up (Zero Ghost Tickets in Downline/Admin History)
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.extensions import db
from app.models.user import User
from app.models.transaction import Transaction
from app.services.balance_notification_service import (
    scan_and_notify_all_low_balance_users,
    create_single_upline_dana_ticket,
    transfer_balance_to_downline,
)


class TestUplineOnDemandTopup(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            'TESTING': True,
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
            'WTF_CSRF_ENABLED': False,
        })
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()

        self.upline = User(name='Juragan Pulsa', phone='081111111111', balance=600000.0, role='vip', is_active=True)
        self.upline.set_password('123456')
        db.session.add(self.upline)
        db.session.flush()

        self.downline = User(
            name='Konter Cabang',
            phone='082222222222',
            balance=45000.0,
            upline_id=self.upline.id,
            is_active=True,
        )
        self.downline.set_password('123456')
        db.session.add(self.downline)

        self.stranger = User(name='Orang Lain', phone='083333333333', balance=500000.0, is_active=True)
        self.stranger.set_password('123456')
        db.session.add(self.stranger)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_01_low_balance_scan_creates_zero_ghost_tickets(self):
        sent_messages = []

        def fake_wa(phone, msg):
            sent_messages.append((phone, msg))
            return True

        with patch('app.services.balance_notification_service.kirim_wa', side_effect=fake_wa):
            res = scan_and_notify_all_low_balance_users(force_all=True)

        self.assertEqual(res['total_low'], 1)
        self.assertEqual(res['notified_uplines'], 1)
        # ZERO pending ghost tickets created in transactions table!
        self.assertEqual(Transaction.query.count(), 0)

        upline_msgs = [m for p, m in sent_messages if p == self.upline.phone]
        self.assertEqual(len(upline_msgs), 1)
        self.assertIn(f'/mitra/topup/{self.downline.id}', upline_msgs[0])

    def test_02_stranger_blocked_from_upline_topup(self):
        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(self.stranger.id)
            sess['_fresh'] = True
        res_stranger = self.client.get(f'/mitra/topup/{self.downline.id}')
        self.assertEqual(res_stranger.status_code, 302)

    def test_03_upline_instant_balance_transfer(self):
        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(self.upline.id)
            sess['_fresh'] = True

        res_get = self.client.get(f'/mitra/topup/{self.downline.id}')
        self.assertEqual(res_get.status_code, 200)
        self.assertIn('Konter Cabang', res_get.get_data(as_text=True))

        with patch('app.services.balance_notification_service.kirim_wa', return_value=True):
            res_post = self.client.post(
                f'/mitra/topup/{self.downline.id}',
                data={'nominal': '150000', 'method': 'saldo'},
            )
        self.assertEqual(res_post.status_code, 302)

        db.session.refresh(self.upline)
        db.session.refresh(self.downline)
        self.assertEqual(float(self.upline.balance), 450000.0)
        self.assertEqual(float(self.downline.balance), 195000.0)

        # Insufficient balance fails safely without changing balances
        ok_fail, _, _ = transfer_balance_to_downline(self.upline, self.downline, 9999999)
        self.assertFalse(ok_fail)

        # Duplicate identical transfer within 10 seconds is blocked (anti-double-click)
        ok_dup, dup_msg, _ = transfer_balance_to_downline(self.upline, self.downline, 150000)
        self.assertFalse(ok_dup)
        self.assertIn('baru saja diproses', dup_msg)

        # Exceeding max single transfer cap (50jt) is blocked
        ok_cap, _, _ = transfer_balance_to_downline(self.upline, self.downline, 60000000)
        self.assertFalse(ok_cap)

    def test_04_downline_riwayat_hides_pending_or_cancelled_upline_tickets(self):
        # Simulate upline clicking DANA Auto (1 ticket created) then cancelling/not paying
        ok, _, trx = create_single_upline_dana_ticket(self.upline, self.downline, 200000)
        self.assertTrue(ok)
        self.assertEqual(trx.status, 'PENDING')

        c_down = self.app.test_client()
        with c_down.session_transaction() as sess:
            sess['_user_id'] = str(self.downline.id)
            sess['_fresh'] = True

        res = c_down.get('/riwayat')
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertNotIn(trx.ref_id, html)

        # Once paid (SUCCESS), it appears cleanly in downline's /riwayat
        trx.status = 'SUCCESS'
        trx.payment_status = 'PAID'
        db.session.commit()
        res2 = c_down.get('/riwayat')
        self.assertIn(trx.ref_id, res2.get_data(as_text=True))

    def test_05_android_assetlinks_and_web_to_apk_bridge(self):
        # 1. Android App Links assetlinks.json returns valid SHA-256 & package_name
        res_al = self.client.get('/.well-known/assetlinks.json')
        self.assertEqual(res_al.status_code, 200)
        al_data = res_al.get_json()
        self.assertIsInstance(al_data, list)
        self.assertEqual(al_data[0]['target']['package_name'], 'com.garudatel.ipay.mobile_flutter')
        self.assertIn('66:D3:D4:F7:A9:EB:CD:DE:A2:36:F6:F0:8E:2B:7A:A0:10:18:7E:BF:39:04:43:4E:99:F8:EC:19:6F:01:1E:7F',
                      al_data[0]['target']['sha256_cert_fingerprints'])

        # 2. Unauthenticated browser visiting /mitra/topup/<id> gets Smart Open-in-App bridge instead of raw login redirect
        res_bridge = self.client.get(
            f'/mitra/topup/{self.downline.id}',
            headers={'User-Agent': 'Mozilla/5.0 (Linux; Android 14) Chrome/120.0.0.0 Mobile Safari/537.36'},
        )
        self.assertEqual(res_bridge.status_code, 200)
        html = res_bridge.get_data(as_text=True)
        self.assertIn('Buka di Aplikasi IPAY', html)
        self.assertIn(f'ipay://open?path=/mitra/topup/{self.downline.id}', html)


if __name__ == '__main__':
    unittest.main(verbosity=2)
