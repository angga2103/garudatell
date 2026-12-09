"""
Verification Suite: Permanent Login Session (No 23-Hour Auto-Expiry) + Single-Device Protection
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.extensions import db
from app.models.user import User
from app.models.device_session_log import DeviceSessionLog
from app.services.session_service import is_session_expired_inactivity, revoke_user_session


class TestPermanentSession(unittest.TestCase):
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

        self.user = User(
            name='Konter Maju',
            phone='081234567890',
            balance=100000.0,
            is_active=True,
            current_session_token='tok_active_device_1',
            active_device_name='Android (Chrome Mobile)',
            active_device_uuid='uuid_hp_1',
            last_active_at=datetime.utcnow() - timedelta(days=14),  # 14 hari tidak aktif
        )
        self.user.set_password('rahasia123')
        db.session.add(self.user)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_01_session_lifetime_90_days_and_no_inactivity_expiry(self):
        self.assertEqual(self.app.config['PERMANENT_SESSION_LIFETIME'], timedelta(days=90))
        self.assertEqual(self.app.config['REMEMBER_COOKIE_DURATION'], timedelta(days=90))
        self.assertFalse(is_session_expired_inactivity(self.user))
        self.assertTrue(self.user.is_session_active())

    def test_02_inactive_14_days_stays_logged_in_and_sets_permanent_cookie(self):
        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(self.user.id)
            sess['_fresh'] = True
            sess['session_token'] = 'tok_active_device_1'

        # Akses halaman saat idle 14 hari -> tetap login, tidak kena AUTO_EXPIRED
        res = self.client.get('/profil')
        self.assertEqual(res.status_code, 200)

        expired_logs = DeviceSessionLog.query.filter_by(
            user_id=self.user.id,
            event_type='AUTO_EXPIRED'
        ).count()
        self.assertEqual(expired_logs, 0)

        # Cookie sesi menjadi permanent
        with self.client.session_transaction() as sess:
            self.assertTrue(sess.permanent)

    def test_03_single_device_conflict_and_kickout_still_enforced(self):
        # 1. Token cookie berbeda (disalip perangkat lain / di-kick admin) -> tetap 401 session_expired
        c2 = self.app.test_client()
        with c2.session_transaction() as sess:
            sess['_user_id'] = str(self.user.id)
            sess['_fresh'] = True
            sess['session_token'] = 'tok_lama_sudah_diganti'

        res_api = c2.get('/api/user/recent-contacts')
        self.assertEqual(res_api.status_code, 401)
        self.assertEqual(res_api.get_json().get('status'), 'session_expired')

        # 2. Perangkat lain mencoba login meskipun user idle 14 hari -> tetap terdeteksi device_conflict
        res_login = self.client.post('/profil', data={
            'action': 'login_step1',
            'username': '081234567890',
            'password': 'rahasia123',
            'device_uuid': 'uuid_hp_lain',
        })
        self.assertEqual(res_login.status_code, 200)
        self.assertEqual(res_login.get_json().get('status'), 'device_conflict')

        # 3. Admin kickout membuat is_session_active() jadi False
        ok, _ = revoke_user_session(self.user, reason='ADMIN_KICKOUT', actor_name='Admin')
        self.assertTrue(ok)
        self.assertFalse(self.user.is_session_active())


if __name__ == '__main__':
    unittest.main(verbosity=2)
