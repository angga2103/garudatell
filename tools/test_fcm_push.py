"""
Automated Verification Suite: FCM Push Notification System (Backend + Admin + Token Sync)
"""
import json
import os
import sys
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.extensions import db
from app.models.user import User
from app.models.push_token import DevicePushToken
from app.services import fcm_service


class DummyTrx:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class TestFcmPushSystem(unittest.TestCase):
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

        self.user = User(name='Budi Konter', phone='081234567890', balance=250000.0)
        self.user.set_password('secret123')
        db.session.add(self.user)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_01_fcm_token_register_bind_and_unregister(self):
        # 1. Invalid token rejected
        res_bad = self.client.post('/api/fcm/register', json={'token': 'short'})
        self.assertEqual(res_bad.status_code, 400)

        # 2. Guest device registers token before login
        token = 'fcm_test_token_' + ('a' * 40)
        res_guest = self.client.post('/api/fcm/register', json={
            'token': token,
            'platform': 'android',
            'app_version': '2.3.4',
        })
        self.assertEqual(res_guest.status_code, 200)
        data = res_guest.get_json()
        self.assertTrue(data['registered'])
        self.assertFalse(data['bound_user'])

        row = DevicePushToken.query.filter_by(token=token).first()
        self.assertIsNotNone(row)
        self.assertIsNone(row.user_id)
        self.assertTrue(row.is_active)

        # 3. Same device registers while logged in via /api/auth_ajax -> binds user_id cleanly
        res_login = self.client.post('/api/auth_ajax', json={
            'action': 'login',
            'phone': '081234567890',
            'password': 'secret123',
        })
        self.assertEqual(res_login.status_code, 200)
        self.assertEqual(res_login.get_json().get('status'), 'success')

        res_bound = self.client.post('/api/fcm/register', json={
            'token': token,
            'platform': 'android',
            'app_version': '2.3.4',
        })
        self.assertEqual(res_bound.status_code, 200)
        self.assertTrue(res_bound.get_json()['bound_user'])
        row = DevicePushToken.query.filter_by(token=token).first()
        self.assertEqual(row.user_id, self.user.id)

        # 4. Unregister detaches user_id while keeping device row
        res_unreg = self.client.post('/api/fcm/unregister', json={'token': token})
        self.assertEqual(res_unreg.status_code, 200)
        row = DevicePushToken.query.filter_by(token=token).first()
        self.assertIsNone(row.user_id)

    def test_02_service_account_save_status_and_clear(self):
        st0 = fcm_service.get_fcm_status()
        # Reject invalid JSON
        ok_bad, _, _ = fcm_service.save_firebase_service_account_json('{"hello": "world"}')
        self.assertFalse(ok_bad)

        fake_sa = {
            'type': 'service_account',
            'project_id': 'ipay-notif-test',
            'client_email': 'firebase-adminsdk@ipay-notif-test.iam.gserviceaccount.com',
            'private_key': '-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----\n',
        }
        ok, msg, pid = fcm_service.save_firebase_service_account_json(json.dumps(fake_sa))
        self.assertTrue(ok)
        self.assertEqual(pid, 'ipay-notif-test')

        st1 = fcm_service.get_fcm_status()
        self.assertTrue(st1['configured'])
        self.assertEqual(st1['project_id'], 'ipay-notif-test')

        fcm_service.clear_firebase_service_account()
        loaded = fcm_service.load_firebase_service_account()
        if not st0['configured']:
            self.assertIsNone(loaded)

    def test_03_build_informative_transaction_push_payloads(self):
        # A. Transaksi sukses dengan SN
        trx_ok = DummyTrx(
            user_id=self.user.id,
            status='SUCCESS',
            sku_code='TSEL50',
            product_name='Telkomsel 50.000',
            target_number='081234567890',
            ref_id='TRX-999',
            payment_method='Saldo',
            amount=51200,
            sn='SN88776655',
        )
        p_ok = fcm_service.build_transaction_push_payload(trx_ok)
        self.assertIsNotNone(p_ok)
        self.assertIn('Transaksi Sukses', p_ok['title'])
        self.assertIn('SN88776655', p_ok['body'])
        self.assertEqual(p_ok['data']['link'], '/riwayat')
        self.assertEqual(p_ok['channel_id'], fcm_service.CHANNEL_TRANSACTIONS)

        # B. Transaksi gagal -> refund info
        trx_fail = DummyTrx(
            user_id=self.user.id,
            status='FAILED',
            sku_code='TSEL50',
            product_name='Telkomsel 50.000',
            target_number='081234567890',
            ref_id='TRX-998',
            payment_method='Saldo',
            amount=51200,
            sn='Gangguan operator',
        )
        p_fail = fcm_service.build_transaction_push_payload(trx_fail)
        self.assertIsNotNone(p_fail)
        self.assertIn('Transaksi Gagal', p_fail['title'])
        self.assertIn('dikembalikan otomatis', p_fail['body'])

        # C. Deposit masuk -> /mutasi
        trx_dep = DummyTrx(
            user_id=self.user.id,
            status='SUCCESS',
            sku_code='DEPOSIT_SALDO',
            product_name='Deposit Saldo',
            target_number='QRIS',
            ref_id='DEP-777',
            payment_method='QRIS',
            amount=150000,
            sn='',
        )
        p_dep = fcm_service.build_transaction_push_payload(trx_dep)
        self.assertIsNotNone(p_dep)
        self.assertIn('Deposit Saldo Masuk', p_dep['title'])
        self.assertIn('Rp 150.000', p_dep['title'])
        self.assertEqual(p_dep['data']['link'], '/mutasi')

        # D. Transaksi pending awal -> None (anti-spam)
        trx_pending = DummyTrx(
            user_id=self.user.id,
            status='PENDING',
            sku_code='TSEL50',
            product_name='Telkomsel 50.000',
            target_number='081234567890',
            ref_id='TRX-997',
            payment_method='Saldo',
            amount=51200,
            sn='',
        )
        self.assertIsNone(fcm_service.build_transaction_push_payload(trx_pending))

    def test_04_send_push_and_deactivate_unregistered_token(self):
        fake_sa = {
            'type': 'service_account',
            'project_id': 'ipay-notif-test',
            'client_email': 'firebase-adminsdk@ipay-notif-test.iam.gserviceaccount.com',
            'private_key': '-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----\n',
        }
        fcm_service.save_firebase_service_account_json(json.dumps(fake_sa))

        good_tok = 'good_token_' + ('x' * 30)
        dead_tok = 'dead_token_' + ('y' * 30)
        db.session.add(DevicePushToken(user_id=self.user.id, token=good_tok, is_active=True))
        db.session.add(DevicePushToken(user_id=self.user.id, token=dead_tok, is_active=True))
        db.session.commit()

        def fake_post(url, headers=None, json=None, timeout=None):
            resp = MagicMock()
            if json['message'].get('token') == dead_tok:
                resp.status_code = 404
                resp.text = '{"error":{"status":"NOT_FOUND","details":[{"errorCode":"UNREGISTERED"}]}}'
                resp.json.return_value = {'error': {'status': 'NOT_FOUND', 'details': [{'errorCode': 'UNREGISTERED'}]}}
            else:
                resp.status_code = 200
                resp.text = '{"name":"projects/ipay-notif-test/messages/123"}'
                resp.json.return_value = {'name': 'projects/ipay-notif-test/messages/123'}
            return resp

        with patch.object(fcm_service, '_get_access_token', return_value='mock_oauth2_token'), \
             patch.object(fcm_service.requests, 'post', side_effect=fake_post):
            sent, _ = fcm_service.send_push_to_user(
                self.user.id,
                title='Promo Akhir Pekan!',
                body='Dapatkan cashback khusus untuk transaksi hari ini.',
                data={'link': '/kategori/emoney'},
                channel_id=fcm_service.CHANNEL_PROMO,
            )
            self.assertEqual(sent, 1)

            # Dead token must be automatically deactivated
            dead_row = DevicePushToken.query.filter_by(token=dead_tok).first()
            good_row = DevicePushToken.query.filter_by(token=good_tok).first()
            self.assertFalse(dead_row.is_active)
            self.assertTrue(good_row.is_active)

            # Topic push with image banner works cleanly
            ok_topic, _ = fcm_service.send_push_to_topic(
                fcm_service.TOPIC_ALL_USERS,
                title='Promo Spesial Bergambar!',
                body='Tarik notifikasi untuk melihat banner promo.',
                data={'action': 'open_url', 'link': '/kategori/emoney'},
                channel_id=fcm_service.CHANNEL_PROMO,
                image_url='https://ipay.my.id/static/img/notif-promo-sample.jpg',
            )
            self.assertTrue(ok_topic)

    def test_05_build_fcm_image_payload_structure(self):
        img_url = 'https://ipay.my.id/static/img/notif-promo-sample.jpg'
        payload = fcm_service._build_fcm_message(
            title='Promo Banner',
            body='Top Up Hemat Hari Ini!',
            target_topic=fcm_service.TOPIC_ALL_USERS,
            data={'link': '/kategori/emoney'},
            channel_id=fcm_service.CHANNEL_PROMO,
            image_url=img_url,
        )
        msg = payload['message']
        self.assertEqual(msg['notification']['image'], img_url)
        self.assertEqual(msg['android']['notification']['image'], img_url)
        self.assertEqual(msg['data']['image_url'], img_url)


if __name__ == '__main__':
    unittest.main(verbosity=2)
