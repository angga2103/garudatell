# =====================================================================
# APK SYNC SERVICE - OTOMATISASI DOWNLOAD APK DARI GITHUB ACTIONS
# =====================================================================
# Menyinkronkan file APK rilis terbaru dari repo GitHub Actions
# ke direktori lokal VPS (app/static/apk/IPAY.apk) secara otomatis
# di latar belakang (background thread) tanpa perlu perintah manual.
# =====================================================================

import os
import json
import time
import threading
import logging
import urllib.request
import urllib.error

logger = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
APK_DIR = os.path.join(BASE_DIR, 'app', 'static', 'apk')
TARGET_APK_FILE = os.path.join(APK_DIR, 'IPAY.apk')
VERSION_JSON_FILE = os.path.join(APK_DIR, 'version.json')
LAST_CHECK_FILE = os.path.join(APK_DIR, 'last_check.json')

GITHUB_REPO = 'angga2103/ipayHybirdapk'
API_URL = f'https://api.github.com/repos/{GITHUB_REPO}/releases/latest'
RAW_DOWNLOAD_FALLBACK = f'https://github.com/{GITHUB_REPO}/releases/latest/download/IPAY-release.apk'

# Global lock agar tidak terjadi multiple download bersamaan
_sync_lock = threading.Lock()
_is_syncing = False


def _get_github_headers(accept_header='application/vnd.github.v3+json'):
    token = os.getenv('GITHUB_TOKEN') or os.getenv('GH_TOKEN')
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) iPay-AutoSync/1.0',
        'Accept': accept_header
    }
    if token:
        headers['Authorization'] = f'Bearer {token}'
    return headers


def fetch_latest_release_info():
    """Mengambil metadata rilis terbaru dari GitHub API."""
    req = urllib.request.Request(
        API_URL,
        headers=_get_github_headers('application/vnd.github.v3+json')
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            if res.status == 200:
                data = json.loads(res.read().decode('utf-8'))
                return data
    except Exception as e:
        logger.warning(f"[APK_SYNC] Gagal menghubungi GitHub API: {e}")
    return None


def get_current_cached_version():
    """Membaca versi lokal yang tersimpan di server dengan field terformat."""
    data = {}
    if os.path.isfile(VERSION_JSON_FILE):
        try:
            with open(VERSION_JSON_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            pass

    tag = data.get('tag_name') or 'v2.1.2'
    size_bytes = data.get('size') or 31495650
    formatted_size = f"{size_bytes / 1024 / 1024:.1f} MB".replace('.', ',')
    clean_ver = tag.lstrip('v')

    return {
        'tag_name': tag,
        'clean_version': clean_ver,
        'size': size_bytes,
        'formatted_size': formatted_size,
        'download_url': 'https://ipay.my.id/download/apk',
        'synced_at': data.get('synced_at') or ''
    }


def download_apk_file(download_url, target_path, expected_size=None):
    """Mengunduh file APK secara atomic dengan buffer chunks."""
    temp_path = f"{target_path}.tmp"
    req = urllib.request.Request(
        download_url,
        headers=_get_github_headers('*/*')
    )

    with urllib.request.urlopen(req, timeout=180) as resp, open(temp_path, 'wb') as out_file:
        chunk_size = 64 * 1024  # 64KB per chunk
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            out_file.write(chunk)

    actual_size = os.path.getsize(temp_path)
    if expected_size and actual_size != expected_size and actual_size < 10 * 1024 * 1024:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise ValueError(f"Ukuran file APK tidak valid! Didapat {actual_size} bytes, diharapkan {expected_size} bytes.")

    # Atomic replace
    if os.path.exists(target_path):
        try:
            os.remove(target_path)
        except Exception:
            pass
    os.replace(temp_path, target_path)
    return actual_size


def sync_latest_apk(force=False):
    """
    Menyelaraskan APK lokal server dengan rilis terbaru di GitHub.
    Mengembalikan: (success: bool, message: str, version_info: dict)
    """
    global _is_syncing
    if not _sync_lock.acquire(blocking=False):
        return False, "Proses sinkronisasi APK sedang berjalan di background.", {}

    _is_syncing = True
    try:
        os.makedirs(APK_DIR, exist_ok=True)
        release_info = fetch_latest_release_info()

        if not release_info:
            return False, "Tidak dapat membaca rilis GitHub API.", {}

        tag_name = release_info.get('tag_name', 'latest')
        assets = release_info.get('assets', [])

        apk_asset = None
        for a in assets:
            name = a.get('name', '').lower()
            if name.endswith('.apk'):
                if 'release' in name:
                    apk_asset = a
                    break
                elif not apk_asset:
                    apk_asset = a

        if not apk_asset:
            return False, "Tidak ditemukan file APK rilis di GitHub.", {}

        download_url = apk_asset.get('browser_download_url')
        expected_size = apk_asset.get('size')
        cached_ver = get_current_cached_version()

        if not force and os.path.isfile(TARGET_APK_FILE):
            if cached_ver.get('tag_name') == tag_name and cached_ver.get('size') == expected_size:
                return True, f"File APK lokal sudah yang terbaru ({tag_name}).", cached_ver

        final_size = download_apk_file(download_url, TARGET_APK_FILE, expected_size)
        version_data = {
            'tag_name': tag_name,
            'size': final_size,
            'download_url': 'https://ipay.my.id/download/apk',
            'synced_at': time.strftime('%Y-%m-%d %H:%M:%S')
        }
        with open(VERSION_JSON_FILE, 'w', encoding='utf-8') as f:
            json.dump(version_data, f, indent=2)

        # Otomatis siarkan notifikasi pembaruan ke Web iPay
        broadcast_apk_update_notification(tag_name)

        logger.info(f"[APK_SYNC] Sukses memperbarui APK ke {tag_name} ({final_size / 1024 / 1024:.2f} MB)")
        return True, f"Berhasil memperbarui file APK ke versi {tag_name} ({final_size / 1024 / 1024:.2f} MB).", version_data

    except Exception as e:
        logger.error(f"[APK_SYNC] Gagal mengunduh APK: {e}")
        return False, f"Terjadi kesalahan saat mengunduh APK: {e}", {}
    finally:
        _is_syncing = False
        _sync_lock.release()


def broadcast_apk_update_notification(tag_name):
    """
    Menyimpan notifikasi pembaruan APK ke database (tabel notifications)
    sehingga seluruh mitra yang membuka web iPay mendapat notifikasi rilis resmi.
    """
    try:
        from app.extensions import db
        from app.models.notification import Notification

        title = f"🚀 Pembaruan Aplikasi IPAY {tag_name} Telah Rilis!"
        existing = Notification.query.filter(
            Notification.title.like(f"%{tag_name}%"),
            Notification.is_broadcast == True
        ).first()

        if existing:
            return  # Sudah pernah disiarkan

        message = (
            f"Aplikasi resmi GarudaTel iPay telah diperbarui ke versi {tag_name} dengan peningkatan penting:\n"
            "• 📄 Download Rekening Koran PDF Langsung di APK: Unduh, pratinjau penuh, simpan PDF ke HP, atau bagikan ke WhatsApp tanpa keluar sesi login.\n"
            "• 📘 Baca & Unduh SOP Paket Data Lebih Lancar: Viewer SOP responsif anti-layar putih serta unduhan PDF resmi SOP kasir langsung di aplikasi.\n"
            "• 🔗 Perbaikan Navigasi WebView & Tautan Eksternal: Menangani tautan tab baru dan unduhan dokumen/backup secara native.\n"
            "• 🛡️ Pembaruan Resmi via ipay.my.id: Unduhan installer dan pengecekan versi langsung melalui domain resmi.\n\n"
            "Ketuk notifikasi ini untuk mengunduh dan memasang versi terbaru. Data kasir & transaksi Anda tersimpan aman!"
        )

        notif = Notification(
            title=title,
            message=message,
            type='system',
            link='/download/apk',
            target_user_id=None,
            is_broadcast=True
        )
        db.session.add(notif)
        db.session.commit()
        logger.info(f"[APK_SYNC] Sukses membuat notifikasi broadcast rilis {tag_name} di Web iPay.")

        # Otomatis kirim Push Notification ke seluruh HP Android (Topic ipay_all)
        try:
            from app.services.fcm_service import async_push_inapp_notification
            async_push_inapp_notification(notif)
        except Exception as fcm_err:
            logger.warning(f"[APK_SYNC] Skip FCM push broadcast APK: {fcm_err}")
    except Exception as e:
        logger.error(f"[APK_SYNC] Gagal membuat notifikasi broadcast APK: {e}")


def trigger_background_sync_if_needed(interval_seconds=300):
    """
    Pemeriksaan cerdas tanpa menghambat respon web (Non-Blocking).
    Jika interval waktu sudah lewat (> 5 menit dari pengecekan terakhir),
    jalankan sinkronisasi otomatis di background thread.
    """
    now = time.time()
    last_check = 0
    if os.path.isfile(LAST_CHECK_FILE):
        try:
            with open(LAST_CHECK_FILE, 'r', encoding='utf-8') as f:
                d = json.load(f)
                last_check = float(d.get('last_check', 0))
        except Exception:
            pass

    cached_ver = get_current_cached_version()
    # Jika tag lokal masih versi lama (< v2.1.2), abaikan interval dan langsung cek
    is_outdated = cached_ver.get('tag_name') in ['v1.0.7', 'v2.0.0', 'v2.1.0', 'v2.1.1']

    if not is_outdated and now - last_check < interval_seconds and os.path.isfile(TARGET_APK_FILE):
        return  # Belum waktunya cek ulang

    # Catat waktu cek sekarang
    try:
        os.makedirs(APK_DIR, exist_ok=True)
        with open(LAST_CHECK_FILE, 'w', encoding='utf-8') as f:
            json.dump({'last_check': now}, f)
    except Exception:
        pass

    # Jalankan pengecekan & unduh di background thread
    t = threading.Thread(target=sync_latest_apk, kwargs={'force': False}, daemon=True)
    t.start()
