# =====================================================================
# FAILED PRODUCTS & SELLER ANALYTICS SERVICE - IPAY
# =====================================================================
# Layanan analitik komprehensif untuk mendeteksi produk dan seller H2H
# yang sering gagal transaksi, menghitung tingkat kegagalan (failure rate),
# mengisolasi gembok admin (is_admin_disabled), dan sinkronisasi seller.
# =====================================================================

import os
import logging
from datetime import datetime, timezone, timedelta
from app.extensions import db, cache
from app.models.transaction import Transaction
from app.models.product import Product

logger = logging.getLogger(__name__)

FAILED_STATUS_LIST = ['FAILED', 'GAGAL', 'CANCELLED', 'BATAL', 'EXPIRED', 'KADALUARSA']
EXCLUDED_INTERNAL_SKUS = ['SALDO', 'TOPUP', 'MANUAL_SALDO', 'DEPOSIT', 'KOMISI', 'DOWNLINE']


def _get_period_bounds(period='30d'):
    """Menghitung waktu batas awal (UTC) berdasarkan WIB (UTC+7)."""
    now_utc = datetime.now(timezone.utc)
    wib_offset = timedelta(hours=7)
    now_wib = now_utc + wib_offset

    p = (period or '30d').lower().strip()
    if p == '24h':
        start_wib = now_wib - timedelta(hours=24)
        label = "24 Jam Terakhir"
    elif p == '7d':
        start_wib = now_wib.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
        label = "7 Hari Terakhir"
    elif p == 'all':
        return None, "Semua Waktu", "all"
    else:  # default 30d
        start_wib = now_wib.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=29)
        label = "30 Hari Terakhir"
        p = "30d"

    start_utc = (start_wib - wib_offset).replace(tzinfo=None)
    return start_utc, label, p


def get_failed_products_analytics(period='30d', filter_mode='all', search_q='', seller_filter='', severity_filter=''):
    """
    Menghasilkan laporan komprehensif produk & seller yang sering gagal:
    - items: daftar produk yang pernah gagal dengan statistik lengkap
    - sellers: ringkasan agregasi performa per seller
    - summary: kartu metrik KPI utama
    - period_label & period_code
    """
    start_utc, period_label, norm_period = _get_period_bounds(period)

    # 1. Query seluruh transaksi di periode tersebut (abaikan transaksi admin manual & deposit internal)
    query = Transaction.query.filter(
        ~Transaction.sku_code.in_(EXCLUDED_INTERNAL_SKUS),
        Transaction.payment_method != 'admin_manual'
    )
    if start_utc is not None:
        query = query.filter(Transaction.created_at >= start_utc)

    trxs = query.order_by(Transaction.id.desc()).all()

    # 2. Peta seluruh produk di katalog
    all_products = Product.query.all()
    prod_map = {p.sku_code: p for p in all_products if p.sku_code}

    sku_buckets = {}
    total_failed_trx = 0
    total_failed_amount = 0.0
    total_success_trx = 0
    total_success_amount = 0.0

    for t in trxs:
        sku = (t.sku_code or 'UNKNOWN').strip()
        st = (t.status or 'PENDING').upper()

        is_failed = st in FAILED_STATUS_LIST
        is_success = st in ['SUCCESS', 'SUKSES']

        if is_failed:
            total_failed_trx += 1
            total_failed_amount += float(t.amount or 0.0)
        elif is_success:
            total_success_trx += 1
            total_success_amount += float(t.amount or 0.0)

        if sku not in sku_buckets:
            p_obj = prod_map.get(sku)
            sku_buckets[sku] = {
                'sku_code': sku,
                'product_obj': p_obj,
                'product_id': p_obj.id if p_obj else None,
                'product_name': (p_obj.name if p_obj and p_obj.name else None) or t.product_name or sku,
                'category': (p_obj.category if p_obj else None) or '-',
                'brand': (p_obj.brand if p_obj else None) or '-',
                'is_active': bool(p_obj.is_active) if p_obj is not None else None,
                'is_admin_disabled': bool(getattr(p_obj, 'is_admin_disabled', False)) if p_obj else False,
                'in_catalog': p_obj is not None,
                'base_price': float(p_obj.base_price or 0.0) if p_obj else float(t.base_price or 0.0),
                'sell_price': float(p_obj.sell_price or 0.0) if p_obj else float(t.amount or 0.0),
                'total_count': 0,
                'success_count': 0,
                'failed_count': 0,
                'pending_count': 0,
                'failed_amount': 0.0,
                'success_amount': 0.0,
                'seller_name': (p_obj.seller_name if p_obj and p_obj.seller_name else None),
                'seller_tele': None,
                'seller_wa': None,
                'last_fail_reason': None,
                'last_fail_time': None,
                'last_fail_target': None,
                'last_fail_ref_id': None,
                'last_fail_trx_id': None,
                'sample_failed_trxs': []
            }

        b = sku_buckets[sku]
        b['total_count'] += 1

        # Seller info dari transaksi terbaru jika katalog kosong
        if t.seller_name and t.seller_name.strip() and t.seller_name.strip() != '-':
            if not b['seller_name']:
                b['seller_name'] = t.seller_name.strip()
        if getattr(t, 'seller_tele', None) and t.seller_tele.strip() and t.seller_tele.strip() != '-':
            if not b['seller_tele']:
                b['seller_tele'] = t.seller_tele.strip()
        if getattr(t, 'seller_wa', None) and t.seller_wa.strip() and t.seller_wa.strip() != '-':
            if not b['seller_wa']:
                b['seller_wa'] = t.seller_wa.strip()

        if is_success:
            b['success_count'] += 1
            b['success_amount'] += float(t.amount or 0.0)
        elif is_failed:
            b['failed_count'] += 1
            b['failed_amount'] += float(t.amount or 0.0)
            if len(b['sample_failed_trxs']) < 5:
                b['sample_failed_trxs'].append({
                    'id': t.id,
                    'ref_id': t.ref_id,
                    'target': t.target_number,
                    'amount': float(t.amount or 0.0),
                    'sn': t.sn or '-',
                    'created_at': (t.created_at + timedelta(hours=7)).strftime('%d/%m/%Y %H:%M') if t.created_at else '-'
                })
            if b['last_fail_time'] is None and t.created_at:
                b['last_fail_trx_id'] = t.id
                b['last_fail_reason'] = (t.sn or 'Gagal dari provider / biller').strip()
                b['last_fail_time'] = (t.created_at + timedelta(hours=7)).strftime('%d/%m %H:%M')
                b['last_fail_target'] = t.target_number
                b['last_fail_ref_id'] = t.ref_id
        else:
            b['pending_count'] += 1

    # 3. Hitung persentase gagal dan evaluasi tingkat keparahan (severity)
    failed_items = []
    seller_agg = {}

    for sku, b in sku_buckets.items():
        if b['failed_count'] == 0:
            continue

        denom = b['success_count'] + b['failed_count']
        fail_rate = (b['failed_count'] / denom * 100.0) if denom > 0 else 100.0
        b['fail_rate'] = round(fail_rate, 1)

        # Klasifikasi severity
        if b['fail_rate'] >= 50.0 and b['failed_count'] >= 2:
            severity = 'CRITICAL'
            severity_label = 'Kritis'
            severity_badge = 'badge-danger'
        elif b['fail_rate'] >= 20.0 or b['failed_count'] >= 3:
            severity = 'WARNING'
            severity_label = 'Waspada'
            severity_badge = 'badge-warning'
        else:
            severity = 'INFO'
            severity_label = 'Normal'
            severity_badge = 'badge-info'

        b['severity'] = severity
        b['severity_label'] = severity_label
        b['severity_badge'] = severity_badge

        if not b['seller_name']:
            b['seller_name'] = 'Digiflazz (General)'

        failed_items.append(b)

        # Agregasi per seller
        slr_key = b['seller_name'].strip()
        if slr_key not in seller_agg:
            seller_agg[slr_key] = {
                'seller_name': slr_key,
                'seller_tele': b['seller_tele'],
                'seller_wa': b['seller_wa'],
                'total_skus': 0,
                'active_skus': 0,
                'locked_skus': 0,
                'total_trx': 0,
                'success_trx': 0,
                'failed_trx': 0,
                'failed_amount': 0.0,
                'skus': []
            }

        s_entry = seller_agg[slr_key]
        s_entry['total_skus'] += 1
        if b['is_active']:
            s_entry['active_skus'] += 1
        if b['is_admin_disabled']:
            s_entry['locked_skus'] += 1
        s_entry['total_trx'] += b['total_count']
        s_entry['success_trx'] += b['success_count']
        s_entry['failed_trx'] += b['failed_count']
        s_entry['failed_amount'] += b['failed_amount']
        if not s_entry['seller_tele'] and b['seller_tele']:
            s_entry['seller_tele'] = b['seller_tele']
        if not s_entry['seller_wa'] and b['seller_wa']:
            s_entry['seller_wa'] = b['seller_wa']
        s_entry['skus'].append(b)

    # Hitung failure rate seller
    seller_list = []
    for s_name, s_data in seller_agg.items():
        s_denom = s_data['success_trx'] + s_data['failed_trx']
        s_data['fail_rate'] = round((s_data['failed_trx'] / s_denom * 100.0) if s_denom > 0 else 100.0, 1)
        seller_list.append(s_data)

    seller_list.sort(key=lambda x: (x['failed_trx'], x['fail_rate']), reverse=True)

    # 4. Filter list produk sesuai parameter pencarian
    filtered_items = []
    q_clean = (search_q or '').lower().strip()
    slr_clean = (seller_filter or '').lower().strip()
    sev_clean = (severity_filter or '').upper().strip()

    for item in failed_items:
        # Filter mode status
        if filter_mode == 'active' and not item['is_active']:
            continue
        elif filter_mode == 'inactive' and item['is_active']:
            continue
        elif filter_mode == 'locked' and not item['is_admin_disabled']:
            continue

        # Filter query teks
        if q_clean:
            match_sku = q_clean in item['sku_code'].lower()
            match_name = q_clean in item['product_name'].lower()
            match_cat = q_clean in item['category'].lower()
            match_slr = q_clean in item['seller_name'].lower()
            if not (match_sku or match_name or match_cat or match_slr):
                continue

        # Filter seller
        if slr_clean and slr_clean != item['seller_name'].lower():
            continue

        # Filter severity
        if sev_clean and item['severity'] != sev_clean:
            continue

        filtered_items.append(item)

    # Urutkan: severity CRITICAL duluan, lalu jumlah gagal terbanyak
    severity_rank = {'CRITICAL': 0, 'WARNING': 1, 'INFO': 2}
    filtered_items.sort(key=lambda x: (severity_rank.get(x['severity'], 9), -x['failed_count'], -x['fail_rate']))

    # Hitung metrik summary
    critical_count = sum(1 for it in failed_items if it['severity'] == 'CRITICAL')
    warning_count = sum(1 for it in failed_items if it['severity'] == 'WARNING')
    active_failed_count = sum(1 for it in failed_items if it['is_active'])
    total_locked_count = Product.query.filter_by(is_admin_disabled=True).count()

    top_seller = seller_list[0] if seller_list else None

    return {
        'products': filtered_items,
        'items': filtered_items,
        'all_failed_count': len(failed_items),
        'sellers': seller_list,
        'period_label': period_label,
        'period_code': norm_period,
        'summary': {
            'total_failed_trx': total_failed_trx,
            'total_failed_amount': total_failed_amount,
            'total_affected_skus': len(failed_items),
            'critical_skus_count': critical_count,
            'warning_skus_count': warning_count,
            'active_failed_count': active_failed_count,
            'total_locked_count': total_locked_count,
            'top_failing_seller': top_seller
        }
    }


def toggle_product_admin_lock(sku_code, target_locked=None):
    """
    Mengubah gembok status admin untuk SKU tertentu:
    - Jika target_locked True: is_admin_disabled = True, is_active = False (Digembok & disembunyikan).
    - Jika target_locked False: is_admin_disabled = False, is_active = True (Gembok dibuka).
    - Jika None: toggle kebalikan dari status saat ini.
    """
    prod = Product.query.filter_by(sku_code=sku_code.strip()).first()
    if not prod:
        return False, f"Produk dengan SKU {sku_code} tidak ditemukan.", None

    if target_locked is None:
        target_locked = not bool(getattr(prod, 'is_admin_disabled', False))

    prod.is_admin_disabled = target_locked
    if target_locked:
        prod.is_active = False
    else:
        prod.is_active = True

    db.session.commit()
    try:
        cache.clear()
    except Exception:
        pass

    state_str = "🔒 DIGEMBOK (Nonaktif)" if target_locked else "🟢 TERBUKA (Aktif Normal)"
    return True, f"Produk {prod.name} ({prod.sku_code}) berhasil diubah menjadi: {state_str}.", prod


def unlock_all_admin_products():
    """Membuka seluruh produk yang saat ini digembok oleh admin."""
    count = Product.query.filter_by(is_admin_disabled=True).count()
    Product.query.filter_by(is_admin_disabled=True).update({
        'is_admin_disabled': False,
        'is_active': True
    })
    db.session.commit()
    try:
        cache.clear()
    except Exception:
        pass
    return count


def set_seller_products_lock(seller_name, lock=True, period='30d'):
    """
    Menggembok atau membuka gembok produk untuk seller tertentu.
    - lock=True: menggembok semua produk gagal milik seller ini
    - lock=False: membuka gembok seluruh produk seller ini
    """
    if not seller_name or not seller_name.strip():
        return 0, "Nama seller tidak valid."

    s_name = seller_name.strip()
    prods = Product.query.filter(db.func.upper(Product.seller_name) == s_name.upper()).all()

    affected_count = 0
    if lock:
        # Hanya gembok produk yang memang tercatat gagal di analytics
        analytics = get_failed_products_analytics(period=period, filter_mode='all', seller_filter=s_name)
        failed_skus = {it['sku_code'] for it in analytics['items']}
        for p in prods:
            if p.sku_code in failed_skus and not getattr(p, 'is_admin_disabled', False):
                p.is_admin_disabled = True
                p.is_active = False
                affected_count += 1
    else:
        for p in prods:
            if getattr(p, 'is_admin_disabled', False) or not p.is_active:
                p.is_admin_disabled = False
                p.is_active = True
                affected_count += 1

    if affected_count > 0:
        db.session.commit()
        try:
            cache.clear()
        except Exception:
            pass

    action_label = "digembok & dinonaktifkan" if lock else "dibuka gemboknya & diaktifkan kembali"
    return affected_count, f"{affected_count} produk seller {s_name} berhasil {action_label}."
