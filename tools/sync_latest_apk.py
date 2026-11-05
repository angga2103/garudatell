#!/usr/bin/env python3
"""
Sync Latest APK Tool for iPay (https://ipay.my.id)
Mengunduh file binary APK rilis terbaru dari GitHub Actions (angga2103/ipayHybirdapk)
ke direktori lokal app/static/apk/IPAY.apk tanpa mengarahkan user ke halaman GitHub.
"""

import os
import sys
import json
import time
import urllib.request
import urllib.error

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
APK_DIR = os.path.join(BASE_DIR, 'app', 'static', 'apk')
TARGET_APK_FILE = os.path.join(APK_DIR, 'IPAY.apk')
VERSION_JSON_FILE = os.path.join(APK_DIR, 'version.json')

GITHUB_REPO = 'angga2103/ipayHybirdapk'
API_URL = f'https://api.github.com/repos/{GITHUB_REPO}/releases/latest'
RAW_DOWNLOAD_FALLBACK = f'https://github.com/{GITHUB_REPO}/releases/latest/download/IPAY-release.apk'


def fetch_latest_release_info():
    """Mengambil metadata rilis terbaru dari GitHub API."""
    req = urllib.request.Request(
        API_URL,
        headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) iPay-Sync/1.0',
            'Accept': 'application/vnd.github.v3+json'
        }
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            if res.status == 200:
                data = json.loads(res.read().decode('utf-8'))
                return data
    except Exception as e:
        print(f"[WARN] Gagal menghubungi GitHub API: {e}")
    return None


def get_current_cached_version():
    """Membaca versi lokal yang tersimpan."""
    if os.path.isfile(VERSION_JSON_FILE):
        try:
            with open(VERSION_JSON_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def download_apk_file(download_url, target_path, expected_size=None):
    """Mengunduh file APK secara atomic dengan buffer chunks."""
    temp_path = f"{target_path}.tmp"
    req = urllib.request.Request(
        download_url,
        headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) iPay-Downloader/1.0',
            'Accept': '*/*'
        }
    )
    
    print(f"[*] Mengunduh dari: {download_url}")
    with urllib.request.urlopen(req, timeout=120) as resp, open(temp_path, 'wb') as out_file:
        total_size = int(resp.headers.get('Content-Length') or expected_size or 0)
        downloaded = 0
        chunk_size = 64 * 1024  # 64KB per chunk
        start_time = time.time()
        
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            out_file.write(chunk)
            downloaded += len(chunk)
            if total_size > 0:
                percent = (downloaded / total_size) * 100
                elapsed = max(time.time() - start_time, 0.1)
                speed = (downloaded / 1024 / 1024) / elapsed
                sys.stdout.write(f"\r    -> Terunduh: {downloaded / 1024 / 1024:.1f} MB / {total_size / 1024 / 1024:.1f} MB ({percent:.1f}%) @ {speed:.2f} MB/s")
                sys.stdout.flush()

    print("\n[*] Download selesai, memvalidasi ukuran file...")
    actual_size = os.path.getsize(temp_path)
    if expected_size and actual_size != expected_size and actual_size < 10 * 1024 * 1024:
        raise ValueError(f"Ukuran file APK tidak valid! Didapat {actual_size} bytes, diharapkan {expected_size} bytes.")
    
    # Atomic rename
    if os.path.exists(target_path):
        try:
            os.remove(target_path)
        except Exception:
            pass
    os.replace(temp_path, target_path)
    return actual_size


def sync_latest_apk(force=False):
    """Menyelaraskan APK lokal server dengan rilis terbaru di GitHub."""
    os.makedirs(APK_DIR, exist_ok=True)
    release_info = fetch_latest_release_info()

    if not release_info:
        print("[!] Tidak dapat membaca data rilis GitHub. Menggunakan link download langsung rilis terbaru...")
        download_url = RAW_DOWNLOAD_FALLBACK
        tag_name = 'latest'
        expected_size = None
    else:
        tag_name = release_info.get('tag_name', 'latest')
        assets = release_info.get('assets', [])
        
        # Cari file APK yang paling sesuai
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
            print("[!] Tidak ditemukan asset file APK pada rilis ini!")
            return False

        download_url = apk_asset.get('browser_download_url')
        expected_size = apk_asset.get('size')
        print(f"[*] Rilis terbaru ditemukan: Tag {tag_name} (File: {apk_asset.get('name')}, Ukuran: {expected_size / 1024 / 1024:.2f} MB)")

    cached_ver = get_current_cached_version()
    if not force and os.path.isfile(TARGET_APK_FILE):
        if cached_ver.get('tag_name') == tag_name and cached_ver.get('size') == expected_size:
            print(f"[OK] File lokal IPAY.apk sudah merupakan versi terbaru ({tag_name}). Tidak perlu download ulang.")
            return True

    try:
        final_size = download_apk_file(download_url, TARGET_APK_FILE, expected_size)
        version_data = {
            'tag_name': tag_name,
            'size': final_size,
            'download_url': 'https://ipay.my.id/download/apk',
            'synced_at': time.strftime('%Y-%m-%d %H:%M:%S')
        }
        with open(VERSION_JSON_FILE, 'w', encoding='utf-8') as f:
            json.dump(version_data, f, indent=2)

        print(f"[SUCCESS] APK berhasil diperbarui! File lokal: {TARGET_APK_FILE} ({final_size / 1024 / 1024:.2f} MB)")
        return True
    except Exception as e:
        print(f"[ERROR] Gagal mengunduh APK: {e}")
        return False


if __name__ == '__main__':
    force_flag = '--force' in sys.argv or '-f' in sys.argv
    print("========================================================")
    print(" iPay APK Sync Engine - Auto Fetch Latest Release")
    print("========================================================")
    success = sync_latest_apk(force=force_flag)
    sys.exit(0 if success else 1)
