"""
Firebase Cloud Messaging (FCM) HTTP v1 Push Notification Service
================================================================
Mengirimkan push notification real-time langsung ke status bar HP Android
(seperti Shopee / Tokopedia / DANA) menggunakan FCM HTTP v1 API resmi.

Keunggulan Arsitektur:
- Tanpa ketergantungan berat (tidak butuh firebase-admin/grpcio).
- OAuth2 JWT RS256 menggunakan `cryptography` (dengan fallback `openssl` CLI di VPS Linux).
- Mendukung konfigurasi fleksibel dari:
  1) Database Setting (`fcm_service_account_json`) — bisa langsung diunggah dari Dashboard Admin!
  2) File lokal `storage/firebase-service-account.json` atau path di env `FIREBASE_SERVICE_ACCOUNT_PATH`
  3) Env `FIREBASE_SERVICE_ACCOUNT_JSON` (raw JSON atau base64)
- Non-blocking (daemon thread) sehingga tidak pernah memperlambat transaksi / checkout.
- Otomatis menonaktifkan token perangkat yang sudah uninstall / kedaluwarsa (`UNREGISTERED`).
"""

import base64
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone, timedelta

import requests
from flask import current_app

logger = logging.getLogger(__name__)

# Topic FCM Global (di-subscribe otomatis oleh semua APK Android IPAY)
TOPIC_ALL_USERS = 'ipay_all'
TOPIC_APP_UPDATES = 'ipay_updates'

# Channel Android (cocok dengan definisi di mobile-flutter/lib/services/fcm_service.dart)
CHANNEL_TRANSACTIONS = 'ipay_transactions'
CHANNEL_PROMO = 'ipay_promo'
CHANNEL_UPDATES = 'ipay_updates'
CHANNEL_SUPPORT = 'ipay_support'
CHANNEL_GENERAL = 'ipay_general'

FCM_SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
GOOGLE_TOKEN_URI = 'https://oauth2.googleapis.com/token'

# Cache OAuth2 Access Token in-memory (berlaku ~55 menit)
_token_lock = threading.Lock()
_cached_access_token = {
    'token': None,
    'expires_at': 0.0,
    'client_email': None,
}

# Deduplikasi ringan agar transaksi yang memicu callback ganda dalam <5 detik tidak spam 2 notif identik
_dedup_lock = threading.Lock()
_recent_push_keys = {}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _format_rupiah(amount) -> str:
    try:
        return f"Rp {float(amount or 0):,.0f}".replace(',', '.')
    except Exception:
        return "Rp 0"


def _wib_str() -> str:
    wib = datetime.now(timezone(timedelta(hours=7)))
    return wib.strftime('%d/%m %H:%M WIB')


def _get_default_sa_paths():
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    env_path = (os.getenv('FIREBASE_SERVICE_ACCOUNT_PATH') or '').strip()
    paths = []
    if env_path:
        paths.append(env_path)
    paths.extend([
        os.path.join(base_dir, 'storage', 'firebase-service-account.json'),
        os.path.join(base_dir, 'app', 'config', 'firebase-service-account.json'),
        os.path.join(base_dir, 'firebase-service-account.json'),
    ])
    return paths


def _parse_service_account_json(raw_text: str):
    if not raw_text:
        return None
    text = raw_text.strip()
    if not text:
        return None
    # Coba parse langsung sebagai JSON
    try:
        data = json.loads(text)
        if isinstance(data, dict) and data.get('project_id') and data.get('private_key') and data.get('client_email'):
            return data
    except Exception:
        pass
    # Coba decode Base64 jika disimpan dalam format base64
    try:
        decoded = base64.b64decode(text).decode('utf-8')
        data = json.loads(decoded)
        if isinstance(data, dict) and data.get('project_id') and data.get('private_key') and data.get('client_email'):
            return data
    except Exception:
        pass
    return None


def load_firebase_service_account():
    """
    Memuat kredensial Firebase Service Account secara aman.
    Urutan prioritas:
    1. Database Setting `fcm_service_account_json`
    2. Environment Variable `FIREBASE_SERVICE_ACCOUNT_JSON`
    3. File JSON lokal (`storage/firebase-service-account.json`, dll)
    """
    # 1. Database Setting (jika sedang dalam Flask app context)
    try:
        from app.models.setting import Setting
        s = Setting.query.filter_by(key='fcm_service_account_json').first()
        if s and s.value:
            parsed = _parse_service_account_json(s.value)
            if parsed:
                return parsed
    except Exception:
        pass

    # 2. Env variable
    env_json = (os.getenv('FIREBASE_SERVICE_ACCOUNT_JSON') or '').strip()
    if env_json:
        parsed = _parse_service_account_json(env_json)
        if parsed:
            return parsed

    # 3. File JSON di disk
    for path in _get_default_sa_paths():
        if path and os.path.isfile(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    parsed = _parse_service_account_json(f.read())
                if parsed:
                    return parsed
            except Exception as e:
                logger.warning(f"[FCM] Gagal membaca file service account {path}: {e}")

    return None


def save_firebase_service_account_json(raw_json_text: str):
    """
    Memvalidasi dan menyimpan Firebase Service Account JSON ke tabel Setting
    serta mereset cache OAuth2 token.
    Returns: (ok: bool, message: str, project_id: str|None)
    """
    parsed = _parse_service_account_json(raw_json_text)
    if not parsed:
        return False, (
            "Format JSON tidak valid. Pastikan file adalah kunci Service Account Firebase "
            "yang memiliki field `project_id`, `client_email`, dan `private_key`."
        ), None

    if parsed.get('type') and parsed.get('type') != 'service_account':
        return False, "File yang diunggah bukan tipe `service_account` dari Firebase Console.", None

    from app.extensions import db
    from app.models.setting import Setting

    clean_json = json.dumps(parsed)
    setting = Setting.query.filter_by(key='fcm_service_account_json').first()
    if not setting:
        setting = Setting(key='fcm_service_account_json', value=clean_json)
        db.session.add(setting)
    else:
        setting.value = clean_json
    db.session.commit()

    # Reset cache token agar langsung memakai kredensial baru
    with _token_lock:
        _cached_access_token['token'] = None
        _cached_access_token['expires_at'] = 0.0
        _cached_access_token['client_email'] = None

    return True, f"Kredensial Firebase berhasil disimpan (Project: {parsed['project_id']}).", parsed['project_id']


def clear_firebase_service_account():
    """Menghapus konfigurasi FCM yang tersimpan di database Setting."""
    from app.extensions import db
    from app.models.setting import Setting
    Setting.query.filter_by(key='fcm_service_account_json').delete()
    db.session.commit()
    with _token_lock:
        _cached_access_token['token'] = None
        _cached_access_token['expires_at'] = 0.0
        _cached_access_token['client_email'] = None


def get_fcm_status():
    """Mengembalikan ringkasan status konfigurasi FCM & statistik perangkat terdaftar untuk Dashboard Admin."""
    sa = load_firebase_service_account()
    total_devices = 0
    logged_in_devices = 0
    try:
        from app.models.push_token import DevicePushToken
        total_devices = DevicePushToken.query.filter_by(is_active=True).count()
        logged_in_devices = DevicePushToken.query.filter(
            DevicePushToken.is_active == True,
            DevicePushToken.user_id.isnot(None)
        ).count()
    except Exception:
        pass

    return {
        'configured': sa is not None,
        'project_id': sa.get('project_id') if sa else None,
        'client_email': sa.get('client_email') if sa else None,
        'total_devices': total_devices,
        'logged_in_devices': logged_in_devices,
    }


def _sign_rs256(signing_input: bytes, private_key_pem: str) -> bytes:
    """Menandatangani JWT header.payload menggunakan RS256 (cryptography -> fallback openssl CLI)."""
    key_bytes = private_key_pem.replace('\\n', '\n').encode('utf-8')
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        private_key = serialization.load_pem_private_key(key_bytes, password=None)
        return private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    except ImportError:
        # Fallback aman menggunakan binary openssl di VPS Linux jika package cryptography belum terpasang
        with tempfile.NamedTemporaryFile('wb', delete=False) as kf:
            kf.write(key_bytes)
            key_path = kf.name
        try:
            proc = subprocess.run(
                ['openssl', 'dgst', '-sha256', '-sign', key_path],
                input=signing_input,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
                timeout=10,
            )
            return proc.stdout
        finally:
            try:
                os.remove(key_path)
            except Exception:
                pass


def _get_access_token(sa: dict):
    """Mengambil OAuth2 Bearer Access Token untuk FCM HTTP v1 API (dengan caching)."""
    now = time.time()
    with _token_lock:
        if (
            _cached_access_token['token']
            and _cached_access_token['client_email'] == sa.get('client_email')
            and now < _cached_access_token['expires_at'] - 120
        ):
            return _cached_access_token['token']

    header = {'alg': 'RS256', 'typ': 'JWT'}
    iat = int(now)
    exp = iat + 3600
    token_uri = sa.get('token_uri') or GOOGLE_TOKEN_URI
    claim_set = {
        'iss': sa['client_email'],
        'scope': FCM_SCOPE,
        'aud': token_uri,
        'iat': iat,
        'exp': exp,
    }

    signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))}.{_b64url(json.dumps(claim_set, separators=(',', ':')).encode('utf-8'))}".encode('ascii')
    signature = _sign_rs256(signing_input, sa['private_key'])
    assertion = f"{signing_input.decode('ascii')}.{_b64url(signature)}"

    resp = requests.post(
        token_uri,
        data={
            'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
            'assertion': assertion,
        },
        timeout=(10, 20),
    )
    if resp.status_code != 200:
        raise RuntimeError(f"OAuth2 token exchange gagal ({resp.status_code}): {resp.text[:300]}")

    body = resp.json()
    access_token = body.get('access_token')
    expires_in = int(body.get('expires_in', 3600))
    if not access_token:
        raise RuntimeError("Response OAuth2 tidak mengandung access_token")

    with _token_lock:
        _cached_access_token['token'] = access_token
        _cached_access_token['expires_at'] = time.time() + expires_in
        _cached_access_token['client_email'] = sa.get('client_email')

    return access_token


def _stringify_data(data: dict) -> dict:
    """FCM HTTP v1 mensyaratkan semua nilai dalam field `data` bertipe string."""
    out = {}
    if not data:
        return out
    for k, v in data.items():
        if v is None:
            continue
        out[str(k)] = str(v)
    return out


def _build_fcm_message(title, body, target_token=None, target_topic=None, data=None, channel_id=CHANNEL_GENERAL, image_url=None):
    clean_title = str(title or 'IPAY').strip()[:140]
    clean_body = str(body or '').strip()
    short_body = clean_body if len(clean_body) <= 240 else clean_body[:237].rstrip() + '...'

    payload_data = _stringify_data(data or {})
    payload_data.setdefault('title', clean_title)
    payload_data.setdefault('body', short_body)
    payload_data.setdefault('big_text', clean_body[:1500])
    payload_data.setdefault('channel_id', channel_id or CHANNEL_GENERAL)
    payload_data.setdefault('click_action', 'FLUTTER_NOTIFICATION_CLICK')
    if image_url:
        payload_data.setdefault('image_url', str(image_url).strip())

    notification_block = {
        'title': clean_title,
        'body': short_body,
    }
    android_notification = {
        'channel_id': channel_id or CHANNEL_GENERAL,
        'sound': 'default',
        'color': '#008779',
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        'notification_priority': 'PRIORITY_HIGH',
    }
    if image_url and str(image_url).strip().startswith(('http://', 'https://')):
        notification_block['image'] = str(image_url).strip()
        android_notification['image'] = str(image_url).strip()

    message = {
        'notification': notification_block,
        'data': payload_data,
        'android': {
            'priority': 'HIGH',
            'ttl': '86400s',
            'notification': android_notification,
        },
        'apns': {
            'payload': {
                'aps': {
                    'sound': 'default',
                    'content-available': 1,
                }
            }
        },
    }
    if target_token:
        message['token'] = target_token
    elif target_topic:
        message['topic'] = target_topic
    else:
        raise ValueError("Target FCM (token atau topic) wajib diisi.")

    return {'message': message}


def _send_fcm_payload(payload: dict, sa: dict = None):
    """Mengirim payload ke endpoint FCM HTTP v1 API. Returns (ok: bool, info: str, error_code: str|None)."""
    if sa is None:
        sa = load_firebase_service_account()
    if not sa:
        return False, "Firebase Service Account belum dikonfigurasi.", "NOT_CONFIGURED"

    try:
        access_token = _get_access_token(sa)
        project_id = sa['project_id']
        url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json; charset=UTF-8',
        }
        resp = requests.post(url, headers=headers, json=payload, timeout=(10, 20))
        if resp.status_code == 200:
            res_json = resp.json()
            return True, res_json.get('name', 'sent'), None

        err_code = None
        try:
            err_body = resp.json().get('error', {})
            err_code = err_body.get('status')
            for detail in err_body.get('details', []):
                if detail.get('errorCode'):
                    err_code = detail.get('errorCode')
                    break
        except Exception:
            pass
        return False, f"HTTP {resp.status_code}: {resp.text[:250]}", err_code
    except Exception as e:
        logger.error(f"[FCM] Exception saat kirim push: {e}")
        return False, str(e), "EXCEPTION"


def send_push_to_topic(topic: str, title: str, body: str, data: dict = None, channel_id: str = CHANNEL_GENERAL, image_url: str = None):
    """Mengirim push notification ke seluruh perangkat yang men-subscribe topic tertentu (mis. `ipay_all`)."""
    sa = load_firebase_service_account()
    if not sa:
        return False, "Firebase Service Account belum dikonfigurasi."
    payload = _build_fcm_message(
        title=title,
        body=body,
        target_topic=topic,
        data=data,
        channel_id=channel_id,
        image_url=image_url,
    )
    ok, info, _ = _send_fcm_payload(payload, sa=sa)
    if ok:
        logger.info(f"[FCM] Push topic '{topic}' terkirim: {title}")
    else:
        logger.warning(f"[FCM] Gagal push topic '{topic}': {info}")
    return ok, info


def send_push_to_token(token: str, title: str, body: str, data: dict = None, channel_id: str = CHANNEL_GENERAL, image_url: str = None):
    """Mengirim push notification ke satu token perangkat tertentu."""
    sa = load_firebase_service_account()
    if not sa:
        return False, "Firebase Service Account belum dikonfigurasi."
    payload = _build_fcm_message(
        title=title,
        body=body,
        target_token=token,
        data=data,
        channel_id=channel_id,
        image_url=image_url,
    )
    ok, info, err_code = _send_fcm_payload(payload, sa=sa)
    if not ok and err_code in ('UNREGISTERED', 'INVALID_ARGUMENT', 'NOT_FOUND'):
        try:
            from app.extensions import db
            from app.models.push_token import DevicePushToken
            row = DevicePushToken.query.filter_by(token=token).first()
            if row:
                row.is_active = False
                db.session.commit()
                logger.info(f"[FCM] Token tidak valid dinonaktifkan: #{row.id}")
        except Exception:
            pass
    return ok, info


def send_push_to_user(user_id: int, title: str, body: str, data: dict = None, channel_id: str = CHANNEL_GENERAL, image_url: str = None):
    """Mengirim push notification ke seluruh perangkat Android aktif milik `user_id`."""
    if not user_id:
        return 0, "user_id kosong"

    sa = load_firebase_service_account()
    if not sa:
        return 0, "Firebase Service Account belum dikonfigurasi."

    from app.models.push_token import DevicePushToken
    tokens = DevicePushToken.query.filter_by(user_id=int(user_id), is_active=True).all()
    if not tokens:
        return 0, "User belum memiliki perangkat Android terdaftar."

    sent_count = 0
    for row in tokens:
        ok, _ = send_push_to_token(
            row.token,
            title=title,
            body=body,
            data=data,
            channel_id=channel_id,
            image_url=image_url,
        )
        if ok:
            sent_count += 1
    return sent_count, f"Terkirim ke {sent_count}/{len(tokens)} perangkat."


def _should_skip_dedup(dedup_key: str, window_seconds: int = 8) -> bool:
    if not dedup_key:
        return False
    now = time.time()
    with _dedup_lock:
        # Bersihkan key lama
        expired = [k for k, ts in _recent_push_keys.items() if now - ts > 60]
        for k in expired:
            _recent_push_keys.pop(k, None)
        last_ts = _recent_push_keys.get(dedup_key)
        if last_ts and (now - last_ts) < window_seconds:
            return True
        _recent_push_keys[dedup_key] = now
    return False


def _run_in_app_thread(app, fn, *args, **kwargs):
    def _worker():
        with app.app_context():
            try:
                fn(*args, **kwargs)
            except Exception as e:
                logger.error(f"[FCM Async] Error: {e}")

    t = threading.Thread(target=_worker, daemon=True)
    t.start()


def async_send_push_to_user(user_id, title, body, data=None, channel_id=CHANNEL_GENERAL, image_url=None, dedup_key=None):
    """Non-blocking push ke satu user. Aman dipanggil dari route/service/callback."""
    if not user_id or _should_skip_dedup(dedup_key):
        return False
    try:
        app = current_app._get_current_object()
        if app.config.get('TESTING'):
            return False
        _run_in_app_thread(app, send_push_to_user, int(user_id), title, body, data, channel_id, image_url)
        return True
    except RuntimeError:
        return False
    except Exception as e:
        logger.error(f"[FCM] Gagal start thread push user: {e}")
        return False


def async_send_push_to_topic(topic, title, body, data=None, channel_id=CHANNEL_GENERAL, image_url=None, dedup_key=None):
    """Non-blocking push broadcast ke topic (mis. `ipay_all`)."""
    if _should_skip_dedup(dedup_key):
        return False
    try:
        app = current_app._get_current_object()
        if app.config.get('TESTING'):
            return False
        _run_in_app_thread(app, send_push_to_topic, topic, title, body, data, channel_id, image_url)
        return True
    except RuntimeError:
        return False
    except Exception as e:
        logger.error(f"[FCM] Gagal start thread push topic: {e}")
        return False


# ==============================================================================
# HELPER INFORMATIF UNTUK BERBAGAI PERISTIWA APLIKASI (ALA SHOPEE / TOKOPEDIA)
# ==============================================================================

def _map_notification_channel(n_type: str, link: str = None) -> str:
    n_type = (n_type or 'info').lower().strip()
    link_low = (link or '').lower()
    if '/download/apk' in link_low or n_type == 'update':
        return CHANNEL_UPDATES
    if n_type == 'promo':
        return CHANNEL_PROMO
    if n_type in ('warning', 'security', 'support') or '/bantuan' in link_low:
        return CHANNEL_SUPPORT
    if n_type in ('transaction', 'deposit', 'balance'):
        return CHANNEL_TRANSACTIONS
    return CHANNEL_GENERAL


def async_push_inapp_notification(notif, image_url=None):
    """
    Otomatis menyiarkan objek `Notification` (dari /admin/notifikasi, APK sync,
    balasan CS, dll) langsung ke HP Android pengguna melalui FCM.
    """
    if not notif:
        return False

    title = getattr(notif, 'title', '') or 'Info IPAY'
    message = getattr(notif, 'message', '') or ''
    n_type = getattr(notif, 'type', 'info') or 'info'
    link = getattr(notif, 'link', None) or '/'
    target_user_id = getattr(notif, 'target_user_id', None)
    is_broadcast = getattr(notif, 'is_broadcast', target_user_id is None)
    notif_id = getattr(notif, 'id', '')
    resolved_image_url = (image_url or getattr(notif, 'image_url', None) or '').strip() or None

    channel_id = _map_notification_channel(n_type, link)
    action = 'app_update' if '/download/apk' in str(link).lower() else 'open_url'
    data = {
        'type': n_type,
        'action': action,
        'link': link,
        'notif_id': str(notif_id),
        'channel_id': channel_id,
    }

    if is_broadcast or not target_user_id:
        return async_send_push_to_topic(
            TOPIC_ALL_USERS,
            title=title,
            body=message,
            data=data,
            channel_id=channel_id,
            image_url=resolved_image_url,
            dedup_key=f"notif_broadcast_{notif_id}_{title[:30]}",
        )
    else:
        return async_send_push_to_user(
            target_user_id,
            title=title,
            body=message,
            data=data,
            channel_id=channel_id,
            image_url=resolved_image_url,
            dedup_key=f"notif_user_{target_user_id}_{notif_id}_{title[:30]}",
        )


def build_transaction_push_payload(trx, event_title=''):
    """
    Menyusun judul, isi informatif, link, dan channel untuk notifikasi HP Android
    dari objek transaksi / deposit.
    Mengembalikan dict atau None jika event tidak perlu di-push ke user (mis. pending awal).
    """
    user_id = getattr(trx, 'user_id', None)
    if not user_id or not str(user_id).isdigit():
        return None

    status_upper = str(getattr(trx, 'status', '') or '').upper()
    sku_code = str(getattr(trx, 'sku_code', '') or '').upper()
    product_name = str(getattr(trx, 'product_name', '') or 'Produk IPAY').strip()
    target_number = str(getattr(trx, 'target_number', '') or '-').strip()
    ref_id = str(getattr(trx, 'ref_id', '') or '-').strip()
    payment_method = str(getattr(trx, 'payment_method', '') or 'Saldo').strip()
    amount = float(getattr(trx, 'amount', 0) or 0)
    sn = str(getattr(trx, 'sn', '') or '').strip()
    amt_str = _format_rupiah(amount)
    is_deposit = sku_code in ('DEPOSIT_SALDO', 'DEPOSIT_MANUAL') or 'DEPOSIT' in str(event_title or '').upper()

    # 1. DEPOSIT BERHASIL MASUK
    if is_deposit:
        if status_upper == 'SUCCESS':
            return {
                'user_id': int(user_id),
                'title': f"💰 Deposit Saldo Masuk +{amt_str}!",
                'body': (
                    f"Top Up saldo melalui {payment_method} (Ref: {ref_id}) telah berhasil masuk ke akun Anda "
                    f"pada {_wib_str()}. Saldo kini siap digunakan untuk bertransaksi!"
                ),
                'channel_id': CHANNEL_TRANSACTIONS,
                'data': {
                    'type': 'deposit',
                    'action': 'open_url',
                    'link': '/mutasi',
                    'ref_id': ref_id,
                },
                'dedup_key': f"trx_push_{ref_id}_SUCCESS",
            }
        elif status_upper in ('FAILED', 'EXPIRED', 'CANCELLED'):
            return {
                'user_id': int(user_id),
                'title': f"⚠️ Deposit {amt_str} Tidak Diproses",
                'body': (
                    f"Tiket deposit {ref_id} ({payment_method}) berstatus {status_upper}. "
                    f"Jika Anda sudah transfer namun saldo belum masuk, ketuk untuk hubungi CS."
                ),
                'channel_id': CHANNEL_TRANSACTIONS,
                'data': {
                    'type': 'deposit',
                    'action': 'open_url',
                    'link': '/deposit',
                    'ref_id': ref_id,
                },
                'dedup_key': f"trx_push_{ref_id}_{status_upper}",
            }
        return None

    # 2. TRANSAKSI PRODUK SUKSES
    if status_upper == 'SUCCESS':
        sn_part = f" • SN/Token: {sn[:80]}" if sn else ""
        return {
            'user_id': int(user_id),
            'title': f"✅ Transaksi Sukses — {product_name}",
            'body': (
                f"Tujuan {target_number} ({amt_str}) telah BERHASIL diproses ({_wib_str()}){sn_part}. "
                f"Ketuk untuk melihat atau mencetak struk."
            ),
            'channel_id': CHANNEL_TRANSACTIONS,
            'data': {
                'type': 'transaction',
                'action': 'open_url',
                'link': '/riwayat',
                'ref_id': ref_id,
            },
            'dedup_key': f"trx_push_{ref_id}_SUCCESS",
        }

    # 3. TRANSAKSI GAGAL / REFUND
    if status_upper in ('FAILED', 'EXPIRED', 'CANCELLED'):
        reason = f" ({sn[:70]})" if sn else ""
        refund_note = "Dana telah dikembalikan otomatis ke saldo Anda." if payment_method.lower() in ('saldo', 'balance', 'saldo akun') else "Silakan cek status pembayaran di Riwayat."
        return {
            'user_id': int(user_id),
            'title': f"❌ Transaksi Gagal — {product_name}",
            'body': (
                f"Pesanan ke {target_number} senilai {amt_str} gagal diproses{reason}. {refund_note}"
            ),
            'channel_id': CHANNEL_TRANSACTIONS,
            'data': {
                'type': 'transaction',
                'action': 'open_url',
                'link': '/riwayat',
                'ref_id': ref_id,
            },
            'dedup_key': f"trx_push_{ref_id}_{status_upper}",
        }

    return None


def async_push_transaction_event(trx, event_title=''):
    """Memicu push notification Android otomatis untuk transaksi sukses/gagal atau deposit masuk."""
    payload = build_transaction_push_payload(trx, event_title=event_title)
    if not payload:
        return False
    return async_send_push_to_user(
        user_id=payload['user_id'],
        title=payload['title'],
        body=payload['body'],
        data=payload['data'],
        channel_id=payload['channel_id'],
        dedup_key=payload['dedup_key'],
    )


def async_push_balance_adjustment(user_id, amount, new_balance, action='add', note='', ref_id=''):
    """Push notifikasi penyesuaian / penambahan saldo oleh Admin."""
    amt_str = _format_rupiah(amount)
    new_str = _format_rupiah(new_balance)
    note_str = f" Ket: {note.strip()}." if note and note.strip() else ""
    if action == 'add':
        title = f"💵 Saldo Ditambahkan +{amt_str}"
        body = f"Admin telah menambahkan saldo +{amt_str} ke akun Anda. Saldo sekarang: {new_str}.{note_str}"
    else:
        title = f"📋 Penyesuaian Saldo -{amt_str}"
        body = f"Terdapat penyesuaian saldo -{amt_str} oleh Admin. Saldo sekarang: {new_str}.{note_str}"

    return async_send_push_to_user(
        user_id=user_id,
        title=title,
        body=body,
        data={'type': 'balance', 'action': 'open_url', 'link': '/mutasi', 'ref_id': str(ref_id or '')},
        channel_id=CHANNEL_TRANSACTIONS,
        dedup_key=f"bal_adj_{user_id}_{ref_id}",
    )


def async_push_low_balance_alert(user_id, current_balance):
    """Push notifikasi pengingat sisa saldo minim agar transaksi toko tidak terganggu."""
    bal_str = _format_rupiah(current_balance)
    return async_send_push_to_user(
        user_id=user_id,
        title=f"⚠️ Sisa Saldo Minim ({bal_str})",
        body=(
            f"Saldo akun IPAY Anda tersisa {bal_str}. Yuk segera isi saldo agar transaksi pelanggan "
            f"di konter tetap lancar tanpa hambatan! Ketuk untuk Deposit."
        ),
        data={'type': 'balance', 'action': 'open_url', 'link': '/deposit'},
        channel_id=CHANNEL_TRANSACTIONS,
        dedup_key=f"low_bal_{user_id}",
    )


def async_push_security_alert(user_id, title, body, link='/profil'):
    """Push notifikasi keamanan akun (login perangkat baru / pergantian perangkat)."""
    return async_send_push_to_user(
        user_id=user_id,
        title=title,
        body=body,
        data={'type': 'security', 'action': 'open_url', 'link': link},
        channel_id=CHANNEL_SUPPORT,
    )


def async_push_reward_event(user_id, title, body, link='/mutasi'):
    """Push notifikasi klaim komisi VIP atau penukaran poin reward."""
    return async_send_push_to_user(
        user_id=user_id,
        title=title,
        body=body,
        data={'type': 'promo', 'action': 'open_url', 'link': link},
        channel_id=CHANNEL_PROMO,
    )
