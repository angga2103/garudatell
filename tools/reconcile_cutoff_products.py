#!/usr/bin/env python3
"""
tools/reconcile_cutoff_products.py
Skrip Rekonsiliasi Forensik Produk CUTOFF DigiFlazz (Telkomsel & Dicky Flash).

Fungsi:
1. Backup database otomatis sebelum eksekusi perubahan.
2. Mengambil status produk aktual dari DigiFlazz API.
3. Mencocokkan setiap SKU dengan database lokal.
4. Mengidentifikasi FALSE CUTOFF vs VALID CUTOFF vs UNVERIFIED.
5. Mendukung mode --dry-run (simulasi tanpa menyentuh database).
6. Mengaktifkan kembali HANYA produk yang terbukti normal di upstream dan tidak digembok admin.
7. Mencatat seluruh perubahan status ke tabel audit trail product_status_logs.
"""

import os
import sys
import shutil
import argparse
from datetime import datetime

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app
from app.extensions import db
from app.models.product import Product, ProductStatusLog, record_product_status_change
from app.services.digiflazz import get_price_list


def backup_database():
    """Membuat salinan cadangan database SQLite sebelum rekonsiliasi."""
    db_path = os.path.join(BASE_DIR, 'app', 'garudatel.db')
    if not os.path.exists(db_path):
        return None
    
    backup_dir = os.path.join(BASE_DIR, 'storage', 'backups')
    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    backup_file = os.path.join(backup_dir, f'garudatel_pre_reconcile_{ts}.db')
    shutil.copy2(db_path, backup_file)
    return backup_file


def run_reconciliation(provider_filter='TELKOMSEL', seller_filter=None, dry_run=True, force_catalog=None):
    app = create_app()
    with app.app_context():
        print("=" * 80)
        mode_str = "SIMULASI (DRY-RUN - TIDAK ADA DATA DIUBAH)" if dry_run else "EKSEKUSI NYATA (APPLY CHANGES)"
        print(f"  SKRIP REKONSILIASI STATUS PRODUK DIGIFLAZZ — [{mode_str}]")
        print("=" * 80)

        # 1. Backup database
        if not dry_run:
            bak_path = backup_database()
            if bak_path:
                print(f"[BACKUP] Database berhasil dibackup ke: {bak_path}\n")
            else:
                print("[BACKUP WARNING] Database app/garudatel.db tidak ditemukan secara lokal.\n")
        else:
            print("[INFO] Mode dry-run aktif. Database tidak akan disentuh.\n")

        # 2. Ambil data katalog terbaru DigiFlazz
        print("[1/3] Mengambil daftar harga produk resmi dari DigiFlazz...")
        pl_items = []
        if force_catalog:
            pl_items = force_catalog
            print(f"  -> Menggunakan katalog input injeksi ({len(pl_items)} SKU).")
        else:
            ok, items, msg = get_price_list(cmd='prepaid')
            if ok and items:
                pl_items = items
                print(f"  -> Berhasil mengambil {len(items)} produk dari DigiFlazz.")
            else:
                print(f"  -> [WARNING] DigiFlazz API tidak mengembalikan katalog riil ({msg}).")
                print("  -> Melanjutkan validasi menggunakan data memori/riwayat.")

        # Buat lookup map dari DigiFlazz: buyer_sku_code -> item
        digi_map = {}
        for it in pl_items:
            sku = it.get('buyer_sku_code')
            if sku:
                digi_map[sku.strip().upper()] = it

        # 3. Query produk lokal yang sedang berstatus CUTOFF (is_active=False dan is_admin_disabled=False)
        q = Product.query.filter(
            Product.is_active == False,
            db.or_(Product.is_admin_disabled == False, Product.is_admin_disabled == None)
        )

        if provider_filter and provider_filter.upper() != 'ALL':
            q = q.filter(Product.brand.ilike(f"%{provider_filter}%"))

        if seller_filter:
            q = q.filter(Product.seller_name.ilike(f"%{seller_filter}%"))

        cutoff_products = q.order_by(Product.brand.asc(), Product.name.asc()).all()
        print(f"\n[2/3] Menganalisis {len(cutoff_products)} produk berstatus CUTOFF di database...")

        false_cutoff_list = []
        valid_cutoff_list = []
        unverified_list = []

        for p in cutoff_products:
            p_sku_upper = (p.sku_code or '').strip().upper()
            upstream = digi_map.get(p_sku_upper)

            if upstream:
                b_stat = bool(upstream.get('buyer_product_status', True))
                s_stat = bool(upstream.get('seller_product_status', True))
                up_price = float(upstream.get('price') or 0.0)

                if b_stat and s_stat:
                    false_cutoff_list.append({
                        'product': p,
                        'upstream': upstream,
                        'result': 'FALSE_CUTOFF'
                    })
                else:
                    valid_cutoff_list.append({
                        'product': p,
                        'upstream': upstream,
                        'result': 'VALID_CUTOFF',
                        'reason': 'Seller Outage' if not s_stat else 'Buyer Outage'
                    })
            else:
                unverified_list.append({
                    'product': p,
                    'result': 'UNVERIFIED'
                })

        # 4. Tampilkan Laporan Hasil Pencocokan
        print("\n" + "=" * 80)
        print("  HASIL AUDIT & KLASIFIKASI SEBELUM REKONSILIASI")
        print("=" * 80)
        print(f"Total Produk CUTOFF Dianalisis : {len(cutoff_products)}")
        print(f"1. FALSE CUTOFF (Normal di Upstream) : {len(false_cutoff_list)} SKU (Dapat Dipulihkan)")
        print(f"2. VALID CUTOFF (Gangguan Riil)      : {len(valid_cutoff_list)} SKU (Tetap Nonaktif)")
        print(f"3. UNVERIFIED (Tidak Muncul di API)  : {len(unverified_list)} SKU (Dipertahankan)")
        print("=" * 80)

        # Cetak sampel produk yang akan dipulihkan
        if false_cutoff_list:
            print("\n--- Sampel Produk FALSE CUTOFF yang Siap Dipulihkan (Top 10) ---")
            print(f"{'SKU':<15} | {'Brand':<10} | {'Nama Produk':<40} | {'Status Upstream'}")
            print("-" * 80)
            for item in false_cutoff_list[:10]:
                p = item['product']
                print(f"{p.sku_code:<15} | {p.brand:<10} | {p.name[:38]:<40} | Normal (B=1, S=1)")

        # 5. Terapkan Rekonsiliasi jika bukan dry-run
        recovered_count = 0
        if not dry_run and false_cutoff_list:
            print("\n[3/3] Menerapkan pemulihan status produk ke database...")
            for item in false_cutoff_list:
                p = item['product']
                up = item['upstream']
                old_status = 'CUTOFF'
                p.is_active = True
                p.last_sync_status = 'NORMAL'
                p.last_sync_at = datetime.utcnow()
                p.status_reason = 'Dipulihkan via Skrip Rekonsiliasi False Cutoff'
                p.updated_at = datetime.utcnow()

                # Perbarui harga modal jika ada perubahan di upstream
                up_price = float(up.get('price') or 0.0)
                if up_price > 0 and p.base_price != up_price:
                    p.base_price = up_price

                record_product_status_change(
                    sku_code=p.sku_code,
                    old_status=old_status,
                    new_status='ACTIVE',
                    source='RECONCILIATION_SCRIPT',
                    reason=p.status_reason,
                    changed_by='reconcile_script'
                )
                recovered_count += 1

            db.session.commit()
            print(f"[SUKSES] Berhasil memulihkan {recovered_count} produk FALSE CUTOFF kembali ke status AKTIF (Normal)!")
        elif dry_run:
            print("\n[DRY-RUN SELESAI] Tidak ada perubahan data yang disimpan ke database.")
            print("Untuk menerapkan pemulihan, jalankan perintah dengan opsi: --apply")

        return {
            'total_cutoff': len(cutoff_products),
            'false_cutoff': len(false_cutoff_list),
            'valid_cutoff': len(valid_cutoff_list),
            'unverified': len(unverified_list),
            'recovered': recovered_count,
            'is_dry_run': dry_run
        }


def main():
    parser = argparse.ArgumentParser(description="GarudaTel v2 - Rekonsiliasi Produk Cutoff DigiFlazz")
    parser.add_argument("--apply", action="store_true", help="Terapkan perubahan status ke database (default: dry-run)")
    parser.add_argument("--provider", default="TELKOMSEL", help="Filter provider (contoh: TELKOMSEL, ALL)")
    parser.add_argument("--seller", default=None, help="Filter seller spesifik (contoh: 'Dicky Flash')")
    args = parser.parse_args()

    run_reconciliation(
        provider_filter=args.provider,
        seller_filter=args.seller,
        dry_run=not args.apply
    )


if __name__ == "__main__":
    main()
