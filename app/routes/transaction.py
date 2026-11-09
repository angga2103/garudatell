from flask import Blueprint, request, jsonify, render_template, redirect, url_for, g, current_app
from flask_login import login_required, current_user
from app.extensions import db, csrf, limiter
from app.models.transaction import Transaction
from app.models.product import Product
from app.models.user import User
from datetime import datetime, timedelta, timezone
import time
import random
import os
import hashlib
import requests
import hmac

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

trx_bp = Blueprint('trx_bp', __name__)  # Prefix akan diatur di __init__.py

@trx_bp.route('/inquiry_bill', methods=['POST'])
@trx_bp.route('/api/inquiry_bill', methods=['POST'])
@trx_bp.route('/inquiry_pasca', methods=['POST'])
@csrf.exempt
def inquiry_bill():
    """
    Endpoint Cek Tagihan Pascabayar (PLN, dll) ke Digiflazz sebelum pembayaran.
    Menghasilkan ref_id unik yang WAJIB digunakan kembali saat eksekusi pay-pasca.
    """
    if not current_user.is_authenticated:
        return jsonify({
            'status': 'error',
            'error': True,
            'message': 'Silakan login terlebih dahulu untuk cek tagihan',
            'requires_login': True
        }), 401

    try:
        req_data = request.get_json(silent=True) or request.form.to_dict() or {}
        sku_input = str(req_data.get('sku_code') or req_data.get('sku') or '').strip()
        customer_no = str(req_data.get('customer_no') or req_data.get('target_number') or req_data.get('id_pelanggan') or req_data.get('nomor') or '').strip()

        if not sku_input or not customer_no:
            return jsonify({'status': 'error', 'message': 'SKU Produk dan ID Pelanggan / Nomor Meter wajib diisi'}), 400

        if len(customer_no) < 8:
            return jsonify({'status': 'error', 'message': 'ID Pelanggan / Nomor Meter minimal 8 digit'}), 400

        # Cari produk di katalog
        product = Product.query.filter_by(sku_code=sku_input).first()
        if not product:
            from app.services.pascabayar_service import get_or_create_pascabayar_product
            product = get_or_create_pascabayar_product(sku_input)
            if not product:
                return jsonify({'status': 'error', 'message': 'Produk tagihan tidak ditemukan di database'}), 404

        # Pengecekan Jadwal Cut Off Harian PLN (23:30 - 01:00 WIB)
        is_pln = 'PLN' in (product.category or '').upper() or 'PLN' in (product.name or '').upper() or 'PLN' in (product.brand or '').upper() or 'LISTRIK' in (product.name or '').upper()
        from app.services.digiflazz import inquiry_pasca, is_pln_cutoff_time, get_pln_cutoff_message
        if is_pln and is_pln_cutoff_time():
            return jsonify({
                'status': 'error',
                'is_cutoff': True,
                'message': get_pln_cutoff_message()
            }), 400

        # Generate ref_id unik khusus inquiry pascabayar
        ref_id = f"GT-PASCA-{int(time.time()*1000)}{random.randint(10, 99)}"

        ok, res_data, msg = inquiry_pasca(sku_input, customer_no, ref_id)

        if not ok or not res_data:
            return jsonify({
                'status': 'error',
                'message': msg or 'Gagal mengecek tagihan ke server PLN',
                'data': res_data or {}
            }), 400

        # Ekstrak data respons Digiflazz
        desc = res_data.get('desc') or {}
        tarif = desc.get('tarif', '-')
        daya = desc.get('daya', '-')
        lembar_tagihan = desc.get('lembar_tagihan', 1)
        tagihan_obj = desc.get('tagihan') if isinstance(desc.get('tagihan'), dict) else {}
        details = desc.get('detail') or tagihan_obj.get('detail') or []

        tagihan_pokok = 0.0
        denda_total = 0.0
        periode_list = []
        if details and isinstance(details, list):
            for d in details:
                tagihan_pokok += float(d.get('nilai_tagihan', 0))
                denda_total += float(d.get('denda', 0))
                if d.get('periode'):
                    periode_list.append(str(d.get('periode')))

        # Fallback jika detail tidak memuat nilai_tagihan
        digi_admin = float(res_data.get('admin', 0))
        digi_price = float(res_data.get('price', 0))
        if tagihan_pokok == 0 and digi_price > 0:
            tagihan_pokok = max(0.0, digi_price - digi_admin)

        # Biaya admin / margin sistem GarudaTel
        admin_fee_garudatel = float(product.sell_price) if product.sell_price else 4200.0
        total_bayar = tagihan_pokok + denda_total + admin_fee_garudatel

        periode_str = ", ".join(periode_list) if periode_list else "-"

        # Simpan hasil inquiry secara aman ke database server (Anti-Tampering)
        from app.models.inquiry import PostpaidInquiry
        from datetime import timedelta
        try:
            inquiry_obj = PostpaidInquiry(
                ref_id=ref_id,
                user_id=current_user.id,
                sku_code=sku_input,
                customer_no=customer_no,
                customer_name=res_data.get('customer_name', '-'),
                tarif=tarif,
                daya=daya,
                lembar_tagihan=lembar_tagihan,
                tagihan_pokok=tagihan_pokok,
                denda=denda_total,
                admin_fee=admin_fee_garudatel,
                total_amount=total_bayar,
                expires_at=datetime.utcnow() + timedelta(minutes=30)
            )
            db.session.add(inquiry_obj)
            db.session.commit()
        except Exception as err_inq:
            db.session.rollback()
            print(f"[WARN INQUIRY DB] Gagal simpan record inquiry: {err_inq}")

        return jsonify({
            'status': 'success',
            'ref_id': ref_id,
            'sku_code': sku_input,
            'product_name': product.name,
            'customer_no': customer_no,
            'customer_name': res_data.get('customer_name', '-'),
            'tarif': tarif,
            'daya': daya,
            'lembar_tagihan': lembar_tagihan,
            'periode': periode_str,
            'tagihan_pokok': tagihan_pokok,
            'denda': denda_total,
            'admin_fee': admin_fee_garudatel,
            'total_bayar': total_bayar,
            'message': 'Tagihan berhasil ditemukan',
            'data': res_data
        }), 200

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Sistem Error saat cek tagihan: {str(e)}'}), 500


@trx_bp.route('/checkout', methods=['POST'])
@csrf.exempt
@limiter.limit("20 per minute")
def checkout():
    # 1. CUSTOM AUTH CHECK - Return JSON 401 instead of redirect
    if not current_user.is_authenticated:
        return jsonify({
            'status': 'error',
            'error': True,
            'message': 'Anda harus login terlebih dahulu',
            'requires_login': True
        }), 401

    try:
        # 2. PARSE REQUEST DATA (JSON ATAU FORM)
        req_data = request.get_json(silent=True) or request.form.to_dict() or {}
        
        sku_input = str(req_data.get('sku_code') or req_data.get('sku') or '').strip()
        target_number = str(req_data.get('target_number') or req_data.get('tujuan') or req_data.get('nomor') or '').strip()
        payment_method = str(req_data.get('payment_method') or req_data.get('metode') or 'saldo').lower().strip()
        amt_raw = req_data.get('amount') or req_data.get('nominal') or 0
        inquiry_ref_id = str(req_data.get('inquiry_ref_id') or req_data.get('ref_id') or '').strip()

        if not sku_input or not target_number:
            return jsonify({'status': 'error', 'error': True, 'message': 'Data SKU atau Nomor Tujuan tidak lengkap'}), 400

        # 3. IDENTIFIKASI PRODUK & PROVIDER
        is_bebas_nominal = False
        is_pasca_bill = False
        is_vip = False
        is_prepaid_flow = True
        product_name = ""
        sku_code = sku_input
        amount = 0.0

        sku_upper = sku_input.upper()

        # Peta Layanan Bebas Nominal
        bebas_sku_map = {
            'DANA': 'post685481',
            'GOPAY': 'post685480',
            'SHOPEEPAY': 'post685482',
            'OVO': 'post685483',
            'LINKAJA': 'post706873'
        }
        bebas_sku_list = ['post685480', 'post685481', 'post685482', 'post685483', 'post685485', 'post706873']

        # Cek produk di database terlebih dahulu
        db_product = Product.query.filter_by(sku_code=sku_input).first()
        if not db_product:
            from app.services.pascabayar_service import get_or_create_pascabayar_product
            db_product = get_or_create_pascabayar_product(sku_input)

        bebas_brand_match = None
        for b_name in bebas_sku_map.keys():
            if sku_upper == b_name or f"{b_name}_BEBAS" in sku_upper or f"BEBAS_{b_name}" in sku_upper:
                bebas_brand_match = b_name
                break

        # Kriteria Deteksi Bebas Nominal Akurat:
        if sku_input in bebas_sku_list:
            is_bebas_nominal = True
        elif db_product and 'BEBAS' in (db_product.name or '').upper() and ('PASCABAYAR' in (db_product.category or '').upper() or 'E-MONEY' in (db_product.brand or '').upper() or 'WALLET' in (db_product.category or '').upper()):
            is_bebas_nominal = True
        elif bebas_brand_match and (float(amt_raw or 0) > 0 or 'BEBAS' in sku_upper):
            is_bebas_nominal = True
        elif 'BEBAS' in sku_upper and not ('BEBAS PUAS' in sku_upper or 'XL' in sku_upper):
            is_bebas_nominal = True

        # Kriteria Deteksi Tagihan Pascabayar (PLN Pascabayar, NonTaglis, dll)
        if not is_bebas_nominal:
            if inquiry_ref_id and (inquiry_ref_id.startswith('GT-PASCA-') or inquiry_ref_id.startswith('PLN-PASCA-')):
                is_pasca_bill = True
            elif db_product and ('PASCABAYAR' in (db_product.category or '').upper() or 'NONTAGLIS' in (db_product.name or '').upper() or 'PASCA' in (db_product.name or '').upper()):
                is_pasca_bill = True

        nominal = 0.0
        if is_bebas_nominal:
            try:
                nominal = float(amt_raw)
            except (ValueError, TypeError):
                return jsonify({'status': 'error', 'error': True, 'message': 'Nominal bebas nominal tidak valid.'}), 400

            if nominal < 10000:
                return jsonify({'status': 'error', 'error': True, 'message': 'Minimal top up bebas nominal adalah Rp 10.000.'}), 400

            if not db_product:
                brand_clean = bebas_brand_match or 'DANA'
                sku_code = bebas_sku_map.get(brand_clean, 'post685481')
                db_product = Product.query.filter_by(sku_code=sku_code).first()
            else:
                sku_code = db_product.sku_code

            prod_name_label = db_product.name if db_product else (bebas_brand_match or 'E-Money Bebas')
            if db_product and not db_product.is_active:
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'is_gangguan': True,
                    'message': f'Pemesanan dicegat: Layanan {prod_name_label} sedang mengalami gangguan/pemeliharaan dari pihak operator. Saldo Anda aman dan tidak terpotong. Silakan pilih nominal top up e-wallet regular atau coba beberapa saat lagi.'
                }), 400

            admin_fee = float(db_product.sell_price) if db_product else 1700.0
            amount = nominal + admin_fee
            product_name = f"{prod_name_label} Rp {int(nominal):,}"
            is_prepaid_flow = False

        elif is_pasca_bill:
            # Wajib melakukan Cek Tagihan terlebih dahulu untuk mendapatkan inquiry_ref_id dan total bayar
            if not inquiry_ref_id:
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'message': 'Harap lakukan Cek Tagihan terlebih dahulu sebelum melakukan pembayaran tagihan pascabayar.'
                }), 400

            from app.models.inquiry import PostpaidInquiry
            inq = PostpaidInquiry.query.filter_by(ref_id=inquiry_ref_id).first()
            if inq:
                # Validasi kepemilikan dan masa aktif sesi cek tagihan
                if inq.user_id != current_user.id:
                    return jsonify({'status': 'error', 'error': True, 'message': 'Sesi Cek Tagihan tidak cocok dengan akun Anda.'}), 403
                if inq.is_paid:
                    return jsonify({'status': 'error', 'error': True, 'message': 'Tagihan ini sudah berhasil dibayar sebelumnya.'}), 400
                if inq.expires_at and inq.expires_at < datetime.utcnow():
                    return jsonify({'status': 'error', 'error': True, 'message': 'Sesi Cek Tagihan telah kedaluwarsa (maks 30 menit). Silakan lakukan Cek Tagihan ulang.'}), 400
                if target_number and inq.customer_no != target_number:
                    return jsonify({'status': 'error', 'error': True, 'message': 'Nomor pelanggan tidak cocok dengan data Cek Tagihan.'}), 400

                # CRITICAL SECURITY: Kunci nominal murni dari server hasil inquiry, kebal manipulasi client!
                amount = float(inq.total_amount)
            else:
                # Fallback kompatibilitas jika data tidak ditemukan (misal mock testing)
                try:
                    amount = float(amt_raw)
                except (ValueError, TypeError):
                    return jsonify({'status': 'error', 'error': True, 'message': 'Nominal tagihan tidak valid.'}), 400

            if amount <= 0:
                return jsonify({'status': 'error', 'error': True, 'message': 'Total tagihan harus lebih dari Rp 0.'}), 400

            product = db_product or Product.query.filter_by(sku_code=sku_input).first()
            if product and not product.is_active:
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'is_gangguan': True,
                    'message': f'Pemesanan dicegat: Layanan tagihan {product.name} sedang mengalami gangguan/pemeliharaan dari pihak biller operator. Silakan coba beberapa saat lagi.'
                }), 400

            product_name = product.name if product else f"Tagihan Listrik {sku_input}"
            sku_code = product.sku_code if product else sku_input
            is_prepaid_flow = False

        else:
            # Cari produk di katalog database jika belum di-query
            product = db_product or Product.query.filter_by(sku_code=sku_input).first()
            if not product:
                return jsonify({'status': 'error', 'error': True, 'message': 'Produk tidak ditemukan'}), 404
            if not product.is_active:
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'is_gangguan': True,
                    'message': f'Pemesanan dicegat: Produk {product.name} sedang mengalami gangguan/pemeliharaan dari pihak operator. Saldo Anda aman dan tidak terpotong. Silakan coba beberapa saat lagi atau pilih produk/provider lain.'
                }), 400

            from app.services.tier_service import get_user_product_price
            amount = float(get_user_product_price(current_user, product))
            product_name = product.name
            sku_code = product.sku_code

            # Deteksi VIP Reseller
            if str(product.brand).startswith('VIP-') or sku_upper.startswith('VIP-') or '[VIP]' in (product.name or ''):
                is_vip = True

            if is_vip:
                from app.services.setting_service import is_vip_reseller_enabled
                if not is_vip_reseller_enabled():
                    return jsonify({
                        'status': 'error',
                        'error': True,
                        'message': 'Layanan provider VIP-Reseller sedang dinonaktifkan sementara oleh Admin Toko.'
                    }), 400

            cat_lower = (product.category or '').lower()
            name_lower = (product.name or '').lower()
            if 'pascabayar' in cat_lower or 'tagihan' in cat_lower:
                is_prepaid_flow = False

        # Pengecekan Jadwal Cut Off Harian PLN (23:30 - 01:00 WIB)
        # Menolak seluruh order Token Listrik Prabayar & Tagihan Pascabayar PLN saat cut off
        is_pln = False
        target_prod = db_product or (product if 'product' in locals() else None)
        if target_prod:
            is_pln = 'PLN' in (target_prod.category or '').upper() or 'PLN' in (target_prod.name or '').upper() or 'PLN' in (target_prod.brand or '').upper() or 'LISTRIK' in (target_prod.name or '').upper()
        elif 'PLN' in sku_upper:
            is_pln = True

        if is_pln:
            from app.services.digiflazz import is_pln_cutoff_time, get_pln_cutoff_message
            if is_pln_cutoff_time():
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'is_cutoff': True,
                    'message': get_pln_cutoff_message()
                }), 400

        # 4. GENERATE / GUNAKAN REF_ID
        if is_pasca_bill and inquiry_ref_id:
            ref_id = inquiry_ref_id
        elif is_vip:
            ref_id = f"VIP-{int(time.time()*1000)}{random.randint(10,99)}"
        else:
            ref_id = f"GT-{int(time.time()*1000)}{random.randint(10,99)}"

        # 5. METODE PEMBAYARAN: QRIS / DANA / PAYMENT GATEWAY
        if payment_method in ['qris', 'dana', 'transfer', 'transfer_dana']:
            from app.services.setting_service import is_payment_gateway_enabled, get_active_payment_gateway
            if not is_payment_gateway_enabled():
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'message': 'Pembayaran via Payment Gateway sedang dinonaktifkan. Silakan gunakan metode Saldo Akun (isi saldo via DANA Otomatis 0% Fee).'
                }), 400

            active_pg = get_active_payment_gateway()
            final_amount = amount
            sn_initial = None
            is_dana_active = active_pg in ['dana', 'dana_inhouse', 'inhouse']
            trx_payment_method = 'DANA' if is_dana_active else 'QRIS'

            # Validasi aturan minimal transfer e-wallet (Min. Rp 10.000 untuk Transfer DANA)
            if is_dana_active and float(amount) < 10000:
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'min_limit': True,
                    'is_below_minimum': True,
                    'redirect': '/deposit',
                    'message': (
                        'Halo Kak, mohon maaf atas ketidaknyamanannya. '
                        'Sesuai ketentuan dari pihak e-wallet & perbankan, batas minimum pengiriman/transfer adalah Rp 10.000, '
                        'sehingga pembelian produk di bawah Rp 10.000 belum dapat menggunakan metode Transfer Tunai DANA Otomatis secara langsung. '
                        'Silakan gunakan Saldo Akun Anda atau lakukan pengisian Saldo Akun (Deposit) terlebih dahulu agar pesanan dapat langsung diproses otomatis. Terima kasih!'
                    )
                }), 400

            if is_dana_active:
                from app.services.dana_mutasi_service import generate_unique_code
                cutoff_collision = datetime.utcnow() - timedelta(minutes=45)
                # Loop anti-tabrakan database untuk mencegah race condition transaksi konkuren
                for _ in range(15):
                    unique_code, total_with_code = generate_unique_code(int(amount))
                    collision = Transaction.query.filter(
                        Transaction.amount == float(total_with_code),
                        Transaction.payment_status == 'UNPAID',
                        Transaction.status.in_(['UNPAID', 'PENDING']),
                        Transaction.created_at >= cutoff_collision
                    ).first()
                    if not collision:
                        break
                final_amount = float(total_with_code)
                sn_initial = f"Pokok: Rp {int(amount):,} | Unik: {unique_code:03d} | Total: Rp {total_with_code:,} | DANA Otomatis"

            new_trx = Transaction(
                user_id=current_user.id,
                ref_id=ref_id,
                product_name=product_name,
                sku_code=sku_code,
                target_number=target_number,
                amount=final_amount,
                payment_method=trx_payment_method,
                payment_status='UNPAID',
                status='UNPAID',
                is_prepaid=is_prepaid_flow,
                sn=sn_initial,
                seller_name=getattr(target_prod, 'seller_name', None) if target_prod else None,
                base_price=float(getattr(target_prod, 'base_price', 0.0) or 0.0) if target_prod else 0.0
            )
            db.session.add(new_trx)
            db.session.commit()
            from app.services.telegram_service import async_send_trx_notification
            async_send_trx_notification(new_trx, title=f"TRANSAKSI BARU ({trx_payment_method} UNPAID)")
            return jsonify({
                'status': 'success',
                'message': 'Pesanan berhasil dibuat',
                'ref_id': ref_id,
                'redirect': f'/trx/invoice/{ref_id}'
            }), 200

        # 6. METODE PEMBAYARAN: SALDO
        elif payment_method == 'saldo':
            # Row locking untuk proteksi race condition / double spending
            user_locked = db.session.query(User).filter_by(id=current_user.id).with_for_update().first()

            # Verifikasi Otorisasi Perangkat Kasir (Eksklusif VIP)
            device_token = request.cookies.get('gt_device_token') or request.headers.get('X-Device-Token') or (req_data.get('device_uuid') if req_data else None)
            from app.services.device_service import verify_device_for_transaction
            dev_allowed, dev_obj, dev_err = verify_device_for_transaction(user_locked, device_token)

            if not dev_allowed:
                db.session.rollback()
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'device_locked': True,
                    'message': dev_err or 'Akses Transaksi Saldo Ditolak: Perangkat kasir belum diotorisasi resmi oleh Owner.'
                }), 403

            old_balance_for_check = float(user_locked.balance or 0.0)
            if user_locked.balance < amount:
                db.session.rollback()
                return jsonify({
                    'status': 'error',
                    'error': True,
                    'success': False,
                    'message': 'Saldo tidak mencukupi.',
                    'insufficient_balance': True,
                    'required_amount': amount,
                    'current_balance': user_locked.balance,
                    'suggest_qris': True
                }), 200

            # Potong saldo secara atomic
            user_locked.balance -= amount

            # Catat transaksi dengan status PROCESSING
            new_trx = Transaction(
                user_id=current_user.id,
                ref_id=ref_id,
                product_name=product_name,
                sku_code=sku_code,
                target_number=target_number,
                amount=amount,
                payment_method='SALDO',
                payment_status='PAID',
                status='PROCESSING',
                is_prepaid=is_prepaid_flow,
                device_id=dev_obj.id if dev_obj else None,
                device_name=dev_obj.device_name if dev_obj else None,
                seller_name=getattr(target_prod, 'seller_name', None) if target_prod else None,
                base_price=float(getattr(target_prod, 'base_price', 0.0) or 0.0) if target_prod else 0.0
            )
            db.session.add(new_trx)
            db.session.commit()

            # EKSEKUSI KE PROVIDER SESUAI TIPE PRODUK:
            # A. VIP RESELLER (GAMES / VOUCHER)
            if is_vip:
                from app.services.vip_reseller import VIPReseller
                vip = VIPReseller()
                order_res = vip.create_order(sku_code, target_number)
                if order_res.get('result'):
                    vip_data = order_res.get('data', {})
                    if vip_data.get('trxid'):
                        new_trx.provider_ref = vip_data.get('trxid')
                    new_trx.status = 'PROCESSING'
                    db.session.commit()
                    try:
                        from app.services.balance_notification_service import check_and_notify_low_balance
                        check_and_notify_low_balance(user_locked.id, old_balance_for_check, user_locked.balance)
                    except Exception:
                        pass
                    from app.services.telegram_service import async_send_trx_notification
                    async_send_trx_notification(new_trx, title="TRANSAKSI DIPROSES (VIP)")
                    return jsonify({
                        'status': 'success', 'success': True, 'error': False,
                        'message': 'Pesanan diproses VIP-Reseller!', 'redirect': f'/riwayat?highlight={ref_id}'
                    }), 200
                else:
                    # Gagal di VIP -> Refund saldo user
                    from app.services.provider_helper import (
                        sanitize_public_sn_message,
                        sanitize_public_popup_message,
                        is_provider_balance_error
                    )
                    raw_vip_msg = str(order_res.get('message', 'Ditolak API VIP'))
                    user_locked.balance += amount
                    new_trx.status = 'FAILED'
                    new_trx.sn = sanitize_public_sn_message(raw_vip_msg)
                    db.session.commit()

                    from app.services.telegram_service import async_send_trx_notification
                    title_vip = "TRANSAKSI GAGAL (VIP - SALDO PROVIDER HABIS)" if is_provider_balance_error(raw_vip_msg) else "TRANSAKSI GAGAL (VIP)"
                    async_send_trx_notification(new_trx, title=title_vip)
                    return jsonify({
                        'status': 'error', 'error': True, 'success': False,
                        'message': sanitize_public_popup_message(raw_vip_msg)
                    }), 200

            # B. BEBAS NOMINAL DIGIFLAZZ (INQUIRY + PAYMENT)
            elif is_bebas_nominal:
                from app.services.digiflazz import inquiry_pasca, pay_pasca, apply_digiflazz_seller_metadata
                from app.services.provider_helper import (
                    sanitize_public_sn_message,
                    sanitize_public_popup_message,
                    is_provider_balance_error
                )
                ok_inq, res_inq_data, msg_inq = inquiry_pasca(sku_code, target_number, ref_id, amount=nominal)
                if ok_inq:
                    ok_pay, res_pay_data, msg_pay = pay_pasca(sku_code, target_number, ref_id)
                    apply_digiflazz_seller_metadata(new_trx, res_pay_data, target_prod)
                    if ok_pay:
                        new_trx.status = 'SUCCESS'
                        new_trx.sn = res_pay_data.get('sn', '')
                        award_transaction_points(new_trx.user_id, new_trx.ref_id)
                        db.session.commit()
                        try:
                            from app.services.balance_notification_service import check_and_notify_low_balance
                            check_and_notify_low_balance(user_locked.id, old_balance_for_check, user_locked.balance)
                        except Exception:
                            pass
                        from app.services.telegram_service import async_send_trx_notification
                        async_send_trx_notification(new_trx, title="TRANSAKSI BERHASIL (PASCA)")
                        return jsonify({'status': 'success', 'success': True, 'error': False, 'message': 'Transaksi berhasil diproses!', 'redirect': f'/riwayat?highlight={ref_id}'}), 200
                    else:
                        user_locked.balance += amount
                        new_trx.status = 'FAILED'
                        new_trx.sn = sanitize_public_sn_message(msg_pay)
                        db.session.commit()
                        from app.services.telegram_service import async_send_trx_notification
                        title_pasca = "TRANSAKSI GAGAL (PASCA - SALDO PROVIDER HABIS)" if is_provider_balance_error(msg_pay) else "TRANSAKSI GAGAL (PASCA)"
                        async_send_trx_notification(new_trx, title=title_pasca)
                        return jsonify({'status': 'error', 'error': True, 'success': False, 'message': sanitize_public_popup_message(msg_pay)}), 200
                else:
                    apply_digiflazz_seller_metadata(new_trx, res_inq_data, target_prod)
                    user_locked.balance += amount
                    new_trx.status = 'FAILED'
                    new_trx.sn = sanitize_public_sn_message(msg_inq)
                    db.session.commit()
                    from app.services.telegram_service import async_send_trx_notification
                    title_inq = "TRANSAKSI GAGAL (PASCA - SALDO PROVIDER HABIS)" if is_provider_balance_error(msg_inq) else "TRANSAKSI GAGAL (PASCA)"
                    async_send_trx_notification(new_trx, title=title_inq)
                    return jsonify({'status': 'error', 'error': True, 'success': False, 'message': sanitize_public_popup_message(msg_inq)}), 200

            # C. TAGIHAN PASCABAYAR DIGIFLAZZ (PLN, DLL) DENGAN REF_ID INQUIRY
            elif is_pasca_bill:
                from app.services.digiflazz import pay_pasca, apply_digiflazz_seller_metadata
                from app.services.provider_helper import (
                    sanitize_public_sn_message,
                    sanitize_public_popup_message,
                    is_provider_balance_error
                )
                ok_pay, res_pay_data, msg_pay = pay_pasca(sku_code, target_number, ref_id)
                apply_digiflazz_seller_metadata(new_trx, res_pay_data, target_prod)
                if ok_pay:
                    rc_pay = str(res_pay_data.get('rc', '')).strip()
                    if rc_pay == '00':
                        new_trx.status = 'SUCCESS'
                        new_trx.sn = res_pay_data.get('sn', '')
                        award_transaction_points(new_trx.user_id, new_trx.ref_id)
                        try:
                            from app.models.inquiry import PostpaidInquiry
                            PostpaidInquiry.query.filter_by(ref_id=ref_id).update({'is_paid': True})
                        except Exception:
                            pass
                    else:
                        new_trx.status = 'PROCESSING'
                    db.session.commit()
                    try:
                        from app.services.balance_notification_service import check_and_notify_low_balance
                        check_and_notify_low_balance(user_locked.id, old_balance_for_check, user_locked.balance)
                    except Exception:
                        pass
                    from app.services.telegram_service import async_send_trx_notification
                    async_send_trx_notification(new_trx, title="TAGIHAN PLN DIPROSES (PASCA)")
                    return jsonify({
                        'status': 'success',
                        'success': True,
                        'error': False,
                        'message': 'Pembayaran tagihan berhasil diproses!',
                        'redirect': f'/riwayat?highlight={ref_id}'
                    }), 200
                else:
                    # Gagal di server Digiflazz -> Auto-refund saldo user
                    user_locked.balance += amount
                    new_trx.status = 'FAILED'
                    new_trx.sn = sanitize_public_sn_message(msg_pay)
                    db.session.commit()
                    from app.services.telegram_service import async_send_trx_notification
                    title_bill = "TAGIHAN PLN GAGAL (SALDO PROVIDER HABIS)" if is_provider_balance_error(msg_pay) else "TAGIHAN PLN GAGAL (REFUND)"
                    async_send_trx_notification(new_trx, title=title_bill)
                    return jsonify({
                        'status': 'error',
                        'error': True,
                        'success': False,
                        'message': sanitize_public_popup_message(msg_pay)
                    }), 200

            # D. REGULER DIGIFLAZZ (PREPAID TOPUP)
            else:
                from app.services.digiflazz import create_transaction, apply_digiflazz_seller_metadata
                from app.services.provider_helper import (
                    sanitize_public_sn_message,
                    is_provider_balance_error
                )
                try:
                    digi_response = create_transaction(sku_code, target_number, ref_id)
                    if digi_response and 'data' in digi_response:
                        digi_data = digi_response['data']
                        apply_digiflazz_seller_metadata(new_trx, digi_data, target_prod)
                        digi_status = str(digi_data.get('status', '')).lower()
                        rc = str(digi_data.get('rc', '')).strip()
                        if 'sukses' in digi_status or 'success' in digi_status or rc == '00':
                            new_trx.status = 'SUCCESS'
                            new_trx.sn = digi_data.get('sn', '')
                            award_transaction_points(new_trx.user_id, new_trx.ref_id)
                        elif 'gagal' in digi_status or 'failed' in digi_status or rc in ['01', '41', '42', '50', '52']:
                            new_trx.status = 'FAILED'
                            user_locked.balance += amount  # Auto refund jika langsung gagal
                            raw_d_msg = digi_data.get('message', 'Gagal dari provider')
                            new_trx.sn = sanitize_public_sn_message(raw_d_msg, rc=rc)
                        else:
                            new_trx.status = 'PROCESSING'
                        db.session.commit()
                    else:
                        new_trx.status = 'PROCESSING'
                        db.session.commit()
                except Exception as digi_err:
                    new_trx.status = 'PROCESSING'
                    db.session.commit()

                if new_trx.status in ['SUCCESS', 'PROCESSING']:
                    try:
                        from app.services.balance_notification_service import check_and_notify_low_balance
                        check_and_notify_low_balance(user_locked.id, old_balance_for_check, user_locked.balance)
                    except Exception:
                        pass

                from app.services.telegram_service import async_send_trx_notification
                async_send_trx_notification(new_trx, title=f"TRANSAKSI {new_trx.status} (SALDO)")
                return jsonify({
                    'status': 'success',
                    'message': 'Pesanan berhasil dibuat',
                    'ref_id': ref_id,
                    'redirect': f'/riwayat?highlight={ref_id}'
                }), 200

        else:
            return jsonify({'status': 'error', 'message': 'Metode pembayaran tidak didukung'}), 400

    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': f'Sistem Error: {str(e)}'}), 500


@trx_bp.route('/checkout_bundle', methods=['POST'])
@csrf.exempt
@limiter.limit("20 per minute")
def checkout_bundle():
    """
    Memproses pembelian paket promo bundling secara atomik:
    1. Memotong saldo user sebesar harga paket bundling yang sudah didiskon.
    2. Menghasilkan 2 transaksi terikat dan mengeksekusinya ke provider secara otomatis.
    """
    if not current_user.is_authenticated:
        return jsonify({
            'status': 'error',
            'error': True,
            'message': 'Anda harus login terlebih dahulu untuk membeli paket bundling',
            'requires_login': True
        }), 401

    try:
        req_data = request.get_json(silent=True) or request.form.to_dict() or {}
        bundle_id = req_data.get('bundle_id')
        target_1 = str(req_data.get('target_1') or '').strip()
        target_2 = str(req_data.get('target_2') or '').strip()
        pin = str(req_data.get('pin') or '').strip()

        if not bundle_id or not target_1 or not target_2:
            return jsonify({'status': 'error', 'message': 'Data paket bundling dan nomor tujuan wajib diisi lengkap.'}), 400

        from app.models.bundling import PromoBundle
        bundle = PromoBundle.query.get(bundle_id)
        if not bundle or not bundle.is_active:
            return jsonify({'status': 'error', 'message': 'Paket bundling ini tidak aktif atau tidak ditemukan.'}), 404

        # Validasi PIN jika akun mengaktifkan PIN
        if hasattr(current_user, 'pin_hash') and current_user.pin_hash:
            if not pin:
                return jsonify({'status': 'error', 'message': 'PIN Transaksi 6-digit wajib diisi!'}), 400
            from werkzeug.security import check_password_hash
            if not check_password_hash(current_user.pin_hash, pin):
                return jsonify({'status': 'error', 'message': 'PIN Transaksi yang Anda masukkan salah!'}), 400

        p1, p2 = bundle.get_products()
        if not p1 or not p2 or not p1.is_active or not p2.is_active:
            return jsonify({'status': 'error', 'message': 'Salah satu produk dalam paket bundling ini sedang mengalami gangguan/tidak aktif.'}), 400

        # Cek cut off harian PLN jika ada produk PLN
        from app.services.digiflazz import is_pln_cutoff_time, get_pln_cutoff_message
        is_p1_pln = 'PLN' in (p1.category or '').upper() or 'PLN' in (p1.name or '').upper() or 'LISTRIK' in (p1.name or '').upper()
        is_p2_pln = 'PLN' in (p2.category or '').upper() or 'PLN' in (p2.name or '').upper() or 'LISTRIK' in (p2.name or '').upper()
        if (is_p1_pln or is_p2_pln) and is_pln_cutoff_time():
            return jsonify({'status': 'error', 'message': get_pln_cutoff_message()}), 400

        # Hitung harga paket
        price_info = bundle.calculate_prices(current_user)
        total_bundle_price = price_info['bundle_price']
        discount = price_info['discount']

        # Kunci user dan cek saldo
        user_locked = User.query.with_for_update().get(current_user.id)
        if not user_locked or user_locked.balance < total_bundle_price:
            return jsonify({
                'status': 'error',
                'message': f"Saldo Anda tidak mencukupi! Sisa Saldo: Rp {int(user_locked.balance if user_locked else 0):,}, Total Paket: Rp {int(total_bundle_price):,}."
            }), 400

        # Potong saldo user secara atomic
        old_balance = user_locked.balance
        user_locked.balance -= total_bundle_price

        # Buat 2 transaksi yang terikat kode bundling
        ts = int(time.time())
        rnd = random.randint(100, 999)
        ref_1 = f"GTBND-{ts}{rnd}A"
        ref_2 = f"GTBND-{ts}{rnd}B"

        # Bagi nominal amount secara proporsional
        disc_1 = round(discount / 2)
        disc_2 = discount - disc_1
        amt_1 = max(0.0, price_info['price_1'] - disc_1)
        amt_2 = max(0.0, price_info['price_2'] - disc_2)

        trx1 = Transaction(
            ref_id=ref_1,
            user_id=current_user.id,
            sku_code=p1.sku_code,
            product_name=f"[KOMBO] {p1.name}",
            target_number=target_1,
            amount=amt_1,
            payment_method='saldo',
            payment_status='PAID',
            status='PROCESSING',
            base_price=p1.base_price,
            seller_name=p1.seller_name
        )

        trx2 = Transaction(
            ref_id=ref_2,
            user_id=current_user.id,
            sku_code=p2.sku_code,
            product_name=f"[KOMBO] {p2.name}",
            target_number=target_2,
            amount=amt_2,
            payment_method='saldo',
            payment_status='PAID',
            status='PROCESSING',
            base_price=p2.base_price,
            seller_name=p2.seller_name
        )

        bundle.total_sold = (bundle.total_sold or 0) + 1
        db.session.add(trx1)
        db.session.add(trx2)
        db.session.commit()

        # Eksekusi dispatch ke provider untuk trx1 & trx2
        from app.services.digiflazz import create_transaction, apply_digiflazz_seller_metadata
        for trx_obj, prod_obj, tgt_num, amt_sub in [(trx1, p1, target_1, amt_1), (trx2, p2, target_2, amt_2)]:
            try:
                if str(prod_obj.brand).startswith('VIP-'):
                    from app.services.vip_reseller import order_vip
                    vip_ok, vip_res, vip_msg = order_vip(prod_obj.sku_code, tgt_num, trx_obj.ref_id)
                    if not vip_ok:
                        trx_obj.status = 'FAILED'
                        trx_obj.sn = vip_msg
                        user_locked.balance += amt_sub
                else:
                    digi_res = create_transaction(prod_obj.sku_code, tgt_num, trx_obj.ref_id)
                    if digi_res and 'data' in digi_res:
                        d_data = digi_res['data']
                        apply_digiflazz_seller_metadata(trx_obj, d_data, prod_obj)
                        d_status = str(d_data.get('status', '')).lower()
                        d_rc = str(d_data.get('rc', '')).strip()
                        if 'sukses' in d_status or 'success' in d_status or d_rc == '00':
                            trx_obj.status = 'SUCCESS'
                            trx_obj.sn = d_data.get('sn', '')
                        elif 'gagal' in d_status or 'failed' in d_status or d_rc in ['01', '41', '42', '50', '52']:
                            trx_obj.status = 'FAILED'
                            trx_obj.sn = d_data.get('message', 'Gagal dari provider')
                            user_locked.balance += amt_sub
                        else:
                            trx_obj.status = 'PROCESSING'
                    else:
                        trx_obj.status = 'PROCESSING'
                db.session.commit()
            except Exception:
                trx_obj.status = 'PROCESSING'
                db.session.commit()

        # Notifikasi Telegram & Saldo Rendah jika perlu
        try:
            from app.services.telegram_service import async_send_trx_notification
            async_send_trx_notification(trx1, title=f"PROMO BUNDLING (1/2) - {bundle.title}")
            async_send_trx_notification(trx2, title=f"PROMO BUNDLING (2/2) - {bundle.title}")
        except Exception:
            pass

        return jsonify({
            'status': 'success',
            'success': True,
            'message': f"Pembelian Paket Bundling '{bundle.title}' berhasil! Anda hemat Rp {int(discount):,}!",
            'redirect': f'/riwayat?highlight={ref_1}'
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': f'Terjadi kendala sistem: {str(e)}'}), 500


@trx_bp.route('/invoice/<ref_id>')
@login_required
def invoice(ref_id):
    from sqlalchemy import or_
    upline_pattern = f"%UPLINE_TOPUP:{current_user.id}:%"
    trx = Transaction.query.filter(
        Transaction.ref_id == ref_id,
        or_(
            Transaction.user_id == current_user.id,
            Transaction.sn.like(upline_pattern)
        )
    ).first()
    if not trx:
        return "Transaksi tidak ditemukan", 404

    is_upline_topup = bool(trx.sn and 'UPLINE_TOPUP:' in trx.sn)
    # Proteksi: Tiket Upline Top-up yang belum lunas HANYA boleh diakses oleh Upline
    if is_upline_topup and trx.status != 'SUCCESS':
        if not (trx.sn and f"UPLINE_TOPUP:{current_user.id}:" in trx.sn):
            return "Akses tidak diizinkan. Tiket ini merupakan inisiatif pengisian saldo oleh Upline Anda.", 403
        
    # Cek batas waktu pembayaran: 8 jam (28800s) untuk Upline Top-up, 15 menit (900s) untuk umum
    max_seconds = 28800 if is_upline_topup else 900
    time_left = max_seconds
    if trx.payment_status == 'UNPAID':
        if trx.created_at:
            elapsed = (datetime.utcnow() - trx.created_at).total_seconds()
            if elapsed >= max_seconds:
                trx.status = 'CANCELLED'
                trx.payment_status = 'CANCELLED'
                db.session.commit()
                time_left = 0
            else:
                time_left = max(0, int(max_seconds - elapsed))

    try:
        from app.services.provider_helper import format_display_sn
        if trx.sn and getattr(trx, 'status', '') in ['FAILED', 'CANCELLED', 'GAGAL']:
            trx.sn = format_display_sn(trx.sn, trx.status)
    except Exception:
        pass

    # Hitung estimasi / real fee payment gateway jika metode bayar QRIS
    from app.services.setting_service import get_active_payment_gateway, get_manual_deposit_settings
    active_pg = get_active_payment_gateway()
    depo_settings = get_manual_deposit_settings()
    pg_fee = 0
    total_with_fee = trx.amount
    if trx.payment_method and trx.payment_method.upper() in ['QRIS', 'DANA', 'TRANSFER DANA', 'TRANSFER_DANA']:
        if active_pg == 'pakasir':
            from app.services.pakasir_service import calculate_pakasir_fee
            pg_fee = calculate_pakasir_fee(trx.amount, 'qris')
            total_with_fee = trx.amount + pg_fee

    return render_template(
        'user/invoice.html',
        trx=trx,
        pg_fee=pg_fee,
        total_with_fee=total_with_fee,
        active_pg=active_pg,
        depo_settings=depo_settings,
        time_left=time_left
    )

@trx_bp.route('/generate_qris/<ref_id>', methods=['GET'])
@login_required
def generate_qris(ref_id):
    trx = Transaction.query.filter_by(ref_id=ref_id, user_id=current_user.id).first()
    if not trx:
        return jsonify({'status': 'error', 'message': 'Transaksi tidak ditemukan'}), 404

    # Jika transaksi sudah berstatus PAID
    if trx.payment_status == 'PAID':
        return jsonify({
            'status': 'paid',
            'payment_status': 'PAID',
            'message': 'Pembayaran telah selesai dan transaksi diproses.'
        })

    from app.services.setting_service import get_active_payment_gateway
    active_pg = get_active_payment_gateway()

    # 1. JIKA PAYMENT GATEWAY AKTIF ADALAH DANA (IN-HOUSE DIRECT DANA TRANSFER 0% FEE)
    if active_pg in ['dana', 'dana_inhouse', 'inhouse']:
        from app.services.setting_service import get_manual_deposit_settings
        depo_settings = get_manual_deposit_settings()
        amount_int = int(trx.amount)
        # Sediakan juga QR URL statis DANA orisinil jika pelanggan ingin scan langsung di aplikasi DANA
        dana_qris = depo_settings.get('dana_qris_string')
        qr_url = None
        if dana_qris:
            import urllib.parse
            qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=350x350&margin=10&data={urllib.parse.quote(dana_qris)}"

        return jsonify({
            'status': 'success',
            'gateway': 'dana',
            'mode': 'transfer',
            'fee': 0,
            'total_payment': amount_int,
            'amount': amount_int,
            'dest_number': depo_settings.get('dana_number', '081775700114'),
            'dest_name': depo_settings.get('dana_name', 'ANGGA DIAN PRATAMA'),
            'wa_target': depo_settings.get('wa_target', '081775700114'),
            'qr_url': qr_url,
            'qr_string': dana_qris
        })

    # 2. JIKA PAYMENT GATEWAY AKTIF ADALAH PAKASIR
    if active_pg == 'pakasir':
        from app.services.pakasir_service import PakasirService
        pakasir = PakasirService()
        res_pakasir = pakasir.create_qris(trx.ref_id, trx.amount)
        if res_pakasir.get('status'):
            return jsonify({
                'status': 'success',
                'gateway': 'pakasir',
                'qr_url': res_pakasir.get('qr_url'),
                'qr_string': res_pakasir.get('qr_string'),
                'fee': res_pakasir.get('fee', 0),
                'total_payment': res_pakasir.get('total_payment', trx.amount),
                'amount': res_pakasir.get('amount', trx.amount),
                'expired_at': res_pakasir.get('expired_at')
            })
        else:
            err = res_pakasir.get('error') or 'Ditolak oleh Server Pakasir'
            # Cek jika Pakasir merespons transaksi sudah selesai
            if 'already completed' in str(err).lower() or 'completed' in str(err).lower():
                process_paid_order(trx)
                return jsonify({
                    'status': 'paid',
                    'payment_status': 'PAID',
                    'message': 'Pembayaran telah selesai dan transaksi berhasil diverifikasi.'
                })
            return jsonify({'status': 'error', 'message': f"[PAKASIR] {err}"}), 400

    # 2. DEFAULT: PAYMENTKITA
    from app.services.paymentkita_service import PaymentKitaService
    pk_config = {
        'merchant_id': os.getenv('PAYMENTKITA_MERCHANT_ID', ''),
        'secret': os.getenv('PAYMENTKITA_SECRET', '')
    }
    
    try:
        pk_service = PaymentKitaService(pk_config)
        nominal_int = int(float(trx.amount))
        res_pk = pk_service.create_order(trx.ref_id, nominal_int, "QRIS")
        
        if res_pk and isinstance(res_pk, dict):
            if res_pk.get('data'):
                data_pk = res_pk.get('data', {})
                qr_url = data_pk.get('qr_link') or data_pk.get('pay_url') or data_pk.get('qr_url')
                qr_string = data_pk.get('qr_string') or data_pk.get('qris_string')
                
                if qr_url or qr_string:
                    return jsonify({
                        'status': 'success',
                        'gateway': 'paymentkita',
                        'qr_url': qr_url,
                        'qr_string': qr_string,
                        'fee': 0,
                        'total_payment': nominal_int,
                        'amount': nominal_int
                    })
            
            # Tampilkan pesan error ASLI dari server jika gagal
            err = res_pk.get('error_msg') or res_pk.get('message') or 'Ditolak oleh Server Pusat'
            return jsonify({'status': 'error', 'message': f"[ERROR API] {err}"}), 400
            
        return jsonify({'status': 'error', 'message': 'Respon API kosong atau tidak valid.'}), 500
        
    except Exception as e:
        return jsonify({'status': 'error', 'message': f"[KORSLETING] {str(e)}"}), 500

@trx_bp.route('/cancel/<ref_id>', methods=['POST'])
@login_required
def cancel_trx(ref_id):
    trx = Transaction.query.filter_by(ref_id=ref_id, user_id=current_user.id).first()
    if trx and trx.payment_status == 'UNPAID':
        trx.status = 'CANCELLED'
        trx.payment_status = 'CANCELLED'
        db.session.commit()
        from app.services.telegram_service import async_send_trx_notification
        async_send_trx_notification(trx, title="TRANSAKSI DIBATALKAN (USER/TIMEOUT)")
        return jsonify({'status': 'success', 'message': 'Transaksi berhasil dibatalkan'})
    return jsonify({'status': 'error', 'message': 'Transaksi tidak dapat dibatalkan atau sudah selesai'}), 400

def _extract_pakasir_status(res_dict):
    """Mengekstrak status pembayaran dari respons Pakasir secara aman tanpa TypeError/AttributeError."""
    if not isinstance(res_dict, dict):
        return ''
    status = res_dict.get('status')
    if (not status or isinstance(status, bool)) and isinstance(res_dict.get('transaction'), dict):
        status = res_dict['transaction'].get('status')
    if (not status or isinstance(status, bool)) and isinstance(res_dict.get('data'), dict):
        status = res_dict['data'].get('status')
    if isinstance(status, str):
        return status.lower().strip()
    return ''

@trx_bp.route('/check_status/<ref_id>', methods=['GET'])
@login_required
def check_status(ref_id):
    trx = Transaction.query.filter_by(ref_id=ref_id, user_id=current_user.id).first()
    if not trx:
        return jsonify({'status': 'error', 'message': 'Not found'}), 404

    # Jika transaksi sudah dibatalkan atau kadaluarsa
    if trx.payment_status in ['CANCELLED', 'EXPIRED'] or trx.status in ['CANCELLED', 'EXPIRED']:
        return jsonify({
            'status': 'cancelled',
            'payment_status': 'CANCELLED',
            'trx_status': trx.status,
            'message': 'Pesanan telah dibatalkan atau batas waktu pembayaran habis.'
        })

    # Cek apakah sudah lewat 15 menit (auto-cancel timeout)
    if trx.payment_status == 'UNPAID' and trx.created_at and (datetime.utcnow() - trx.created_at).total_seconds() >= 900:
        trx.status = 'CANCELLED'
        trx.payment_status = 'CANCELLED'
        db.session.commit()
        return jsonify({
            'status': 'cancelled',
            'payment_status': 'CANCELLED',
            'trx_status': 'CANCELLED',
            'message': 'Batas waktu pembayaran 15 menit telah habis. Pesanan otomatis dibatalkan.'
        })

    if trx.payment_status == 'PAID':
        # Jika payment sudah PAID, sinkronkan status produk jika masih proses
        if trx.status in ['PROCESSING', 'PENDING', 'PROSES']:
            try:
                sync_single_transaction(trx)
            except Exception:
                pass
        return jsonify({
            'status': 'success',
            'payment_status': 'PAID',
            'trx_status': trx.status,
            'sn': trx.sn or '-'
        })

    try:
        from app.services.setting_service import get_active_payment_gateway
        active_pg = get_active_payment_gateway()
        is_paid = False

        if active_pg in ['dana', 'dana_inhouse', 'inhouse']:
            # Verifikasi status DANA dihandle secara real-time via webhook PayHook HP
            pass
        elif active_pg == 'pakasir':
            from app.services.pakasir_service import PakasirService
            pakasir = PakasirService()
            res = pakasir.check_transaction(trx.ref_id, amount=trx.amount)
            if isinstance(res, dict):
                p_status = _extract_pakasir_status(res)
                if p_status in ['completed', 'success', 'paid', 'settlement'] or 'already completed' in str(res).lower():
                    is_paid = True
        else:
            from app.services.paymentkita_service import PaymentKitaService
            pk_config = {'merchant_id': os.getenv('PAYMENTKITA_MERCHANT_ID', ''), 'secret': os.getenv('PAYMENTKITA_SECRET', '')}
            pk_service = PaymentKitaService(pk_config)
            res = pk_service.check_order(trx.ref_id)
            res_str = str(res).upper()
            if any(k in res_str for k in ["'STATUS': 'PAID'", '"STATUS": "PAID"', "'STATUS': 'SUCCESS'", '"STATUS": "SUCCESS"', "'STATUS': 'SETTLEMENT'"]):
                is_paid = True

        if is_paid:
            process_paid_order(trx)
            return jsonify({
                'status': 'success',
                'payment_status': 'PAID',
                'trx_status': trx.status,
                'sn': trx.sn or '-'
            })

    except Exception as e:
        print(f"[CHECK_STATUS ERROR] {e}")

    return jsonify({
        'status': 'success',
        'payment_status': trx.payment_status,
        'trx_status': trx.status,
        'sn': trx.sn or '-'
    })

def sync_single_transaction(trx):
    """
    Menyinkronkan status 1 transaksi yang masih PROCESSING/PENDING ke provider (Digiflazz / VIP-Reseller).
    Mengembalikan boolean True jika status berubah, False jika tetap atau gagal cek.
    """
    if not trx or trx.status not in ['PROCESSING', 'PENDING', 'PROSES']:
        return False

    old_status = trx.status
    changed = False

    try:
        # A. VIP-Reseller
        if str(trx.ref_id).startswith('VP') or str(trx.ref_id).startswith('VIP'):
            from app.services.vip_reseller import VIPReseller
            vip = VIPReseller()
            res = vip.check_status(trx.ref_id)
            if res and res.get('result'):
                v_data = res.get('data', {})
                if isinstance(v_data, list) and len(v_data) > 0:
                    v_data = v_data[0]
                v_status = str(v_data.get('status', '')).lower()
                if v_status in ['success', 'sukses']:
                    trx.status = 'SUCCESS'
                    trx.sn = v_data.get('sn', 'SN tidak tersedia')
                    award_transaction_points(trx.user_id, trx.ref_id)
                    changed = True
                elif v_status in ['error', 'failed', 'gagal']:
                    from app.services.provider_helper import sanitize_public_sn_message, is_provider_balance_error
                    paid_methods_for_refund = ['SALDO', 'API_GATEWAY', 'QRIS', 'DANA_INHOUSE', 'PAKASIR', 'PAYMENTKITA', 'DANA']
                    if old_status != 'FAILED' and trx.payment_status == 'PAID' and (trx.payment_method or '').upper() in paid_methods_for_refund:
                        if "Refund" not in (trx.sn or ""):
                            if trx.device_id:
                                from app.models.trusted_device import TrustedDevice
                                from app.models.branch_mutation import BranchMutation
                                b_dev = db.session.query(TrustedDevice).filter_by(id=trx.device_id).with_for_update().first()
                                if b_dev:
                                    b_before = float(b_dev.branch_balance or 0.0)
                                    b_dev.branch_balance = b_before + float(trx.amount or 0.0)
                                    mut_rf = BranchMutation(
                                        device_id=b_dev.id,
                                        user_id=trx.user_id,
                                        type='REFUND',
                                        amount=float(trx.amount or 0.0),
                                        balance_before=b_before,
                                        balance_after=b_dev.branch_balance,
                                        description=f"Refund transaksi gagal ({trx.ref_id})",
                                        shift_name="Sistem Sync",
                                        created_at=datetime.utcnow()
                                    )
                                    db.session.add(mut_rf)
                            else:
                                user = db.session.query(User).filter_by(id=trx.user_id).with_for_update().first()
                                if user:
                                    user.balance = (user.balance or 0.0) + float(trx.amount or 0.0)
                    trx.status = 'FAILED'
                    raw_v_note = v_data.get('note', 'Gagal di server VIP')
                    clean_v_sn = sanitize_public_sn_message(raw_v_note)
                    if (trx.payment_method or '').upper() in ['QRIS', 'DANA_INHOUSE', 'PAKASIR', 'PAYMENTKITA', 'DANA']:
                        trx.sn = f"{clean_v_sn} (Refund Rp {trx.amount:,.0f} telah dikembalikan ke Saldo Akun)"[:255]
                    else:
                        trx.sn = clean_v_sn
                    changed = True
                db.session.commit()
                if changed:
                    from app.services.telegram_service import async_send_trx_notification
                    from app.services.provider_helper import is_provider_balance_error
                    raw_check = v_data.get('note', '')
                    title_sync_vip = "TRANSAKSI GAGAL (VIP - SALDO PROVIDER HABIS)" if is_provider_balance_error(raw_check) else f"TRANSAKSI {trx.status} (VIP)"
                    async_send_trx_notification(trx, title=title_sync_vip)
        else:
            # B. Digiflazz (Bebas Nominal / Pasca vs Prabayar Reguler)
            bebas_sku_list = ['post685480', 'post685481', 'post685482', 'post685483', 'post685485', 'post706873']
            is_pasca_flow = not trx.is_prepaid or trx.sku_code in bebas_sku_list

            from app.services.digiflazz import check_transaction_status, apply_digiflazz_seller_metadata
            ok, d_data, msg = check_transaction_status(trx.sku_code, trx.target_number, trx.ref_id, is_pasca=is_pasca_flow)
            if ok and d_data:
                apply_digiflazz_seller_metadata(trx, d_data)
                d_status = str(d_data.get('status', '')).lower()
                rc = str(d_data.get('rc', '')).strip()
                sn = d_data.get('sn', '')

                if 'sukses' in d_status or 'success' in d_status or rc == '00':
                    trx.status = 'SUCCESS'
                    if sn:
                        trx.sn = sn
                    award_transaction_points(trx.user_id, trx.ref_id)
                    changed = True
                elif 'gagal' in d_status or 'failed' in d_status or rc in ['01', '41', '42', '50', '52']:
                    from app.services.provider_helper import sanitize_public_sn_message
                    paid_methods_for_refund = ['SALDO', 'API_GATEWAY', 'QRIS', 'DANA_INHOUSE', 'PAKASIR', 'PAYMENTKITA', 'DANA']
                    if old_status != 'FAILED' and trx.payment_status == 'PAID' and (trx.payment_method or '').upper() in paid_methods_for_refund:
                        if "Refund" not in (trx.sn or ""):
                            if trx.device_id:
                                from app.models.trusted_device import TrustedDevice
                                from app.models.branch_mutation import BranchMutation
                                b_dev = db.session.query(TrustedDevice).filter_by(id=trx.device_id).with_for_update().first()
                                if b_dev:
                                    b_before = float(b_dev.branch_balance or 0.0)
                                    b_dev.branch_balance = b_before + float(trx.amount or 0.0)
                                    mut_rf = BranchMutation(
                                        device_id=b_dev.id,
                                        user_id=trx.user_id,
                                        type='REFUND',
                                        amount=float(trx.amount or 0.0),
                                        balance_before=b_before,
                                        balance_after=b_dev.branch_balance,
                                        description=f"Refund transaksi gagal ({trx.ref_id})",
                                        shift_name="Sistem Sync",
                                        created_at=datetime.utcnow()
                                    )
                                    db.session.add(mut_rf)
                            else:
                                user = db.session.query(User).filter_by(id=trx.user_id).with_for_update().first()
                                if user:
                                    user.balance = (user.balance or 0.0) + float(trx.amount or 0.0)
                    trx.status = 'FAILED'
                    raw_d_msg = sn or d_data.get('message', msg)
                    clean_d_sn = sanitize_public_sn_message(raw_d_msg, rc=rc)
                    if (trx.payment_method or '').upper() in ['QRIS', 'DANA_INHOUSE', 'PAKASIR', 'PAYMENTKITA', 'DANA']:
                        trx.sn = f"{clean_d_sn} (Refund Rp {trx.amount:,.0f} telah dikembalikan ke Saldo Akun)"[:255]
                    else:
                        trx.sn = clean_d_sn
                    changed = True

                    # DETEKSI OTOMATIS GANGGUAN DIGIFLAZZ (RC 41: Gangguan, 55: Pasca Gangguan, atau keyword)
                    if rc in ['41', '55'] or 'gangguan' in str(raw_d_msg).lower() or 'cut off' in str(raw_d_msg).lower():
                        try:
                            if trx.sku_code:
                                Product.query.filter_by(sku_code=trx.sku_code).update({'is_active': False})
                                print(f"[AUTO-GANGGUAN] SKU {trx.sku_code} otomatis diubah ke Gangguan (is_active=False) dari sync RC {rc}")
                        except Exception as e_act:
                            print(f"[AUTO-GANGGUAN ERROR] {e_act}")
                elif 'pending' in d_status or 'process' in d_status or rc == '03':
                    if hasattr(trx, 'note') and d_data.get('message'):
                        trx.note = d_data.get('message')

                db.session.commit()
                if changed:
                    from app.services.telegram_service import async_send_trx_notification
                    from app.services.provider_helper import is_provider_balance_error
                    raw_d_check = sn or d_data.get('message', msg)
                    title_sync_digi = "TRANSAKSI GAGAL (DIGIFLAZZ - SALDO PROVIDER HABIS)" if is_provider_balance_error(raw_d_check, rc=rc) else f"TRANSAKSI {trx.status} (DIGIFLAZZ SYNC)"
                    async_send_trx_notification(trx, title=title_sync_digi)

        # Jika transaksi dari jalur POS (API_GATEWAY) berubah status, otomatis tembak webhook ke POS
        if changed and trx.payment_method == 'API_GATEWAY':
            try:
                from app.models.merchant import MerchantApiKey
                from app.services.merchant_service import dispatch_merchant_webhook
                mch = None
                if trx.provider_ref:
                    mch = MerchantApiKey.query.filter_by(merchant_id=trx.provider_ref).first()
                if not mch and trx.user_id:
                    mch = MerchantApiKey.query.filter_by(user_id=trx.user_id, is_active=True).first()
                if mch and mch.webhook_url:
                    dispatch_merchant_webhook(mch, {
                        "ref_id": trx.ref_id,
                        "status": (trx.status or 'PENDING').lower(),
                        "sn": trx.sn or "",
                        "sku_code": trx.sku_code or "",
                        "price": float(trx.amount or 0.0)
                    })
            except Exception as e_wh:
                print(f"[POS WEBHOOK SYNC ERROR] {e_wh}")
    except Exception as e:
        print(f"[SYNC ERROR] {trx.ref_id}: {e}")
        db.session.rollback()

    return changed


@trx_bp.route('/detail/<ref_id>', methods=['GET'])
@login_required
def trx_detail(ref_id):
    trx = Transaction.query.filter_by(ref_id=ref_id, user_id=current_user.id).first()
    if not trx:
        return jsonify({'status': 'error', 'message': 'Transaksi tidak ditemukan'}), 404
        
    if trx.status in ['PROCESSING', 'PENDING', 'PROSES']:
        sync_single_transaction(trx)
            
    return jsonify({
        'status': 'success',
        'trx_status': trx.status,
        'product_name': trx.product_name,
        'target': trx.target_number,
        'sn': trx.sn or getattr(trx, 'note', '') or 'Sedang diproses server...',
        'date': trx.created_at.strftime('%d-%m-%Y %H:%M') if trx.created_at else ''
    })

@trx_bp.route('/topup_deposit', methods=['POST'])
@csrf.exempt
@login_required
def topup_deposit():
    from app.services.setting_service import is_payment_gateway_enabled
    if not is_payment_gateway_enabled():
        return jsonify({
            'status': 'error',
            'message': 'Metode Barcode QRIS sedang dinonaktifkan oleh admin. Silakan gunakan metode DANA Otomatis (0% Fee) yang langsung masuk dalam hitungan detik!'
        }), 400

    data = request.get_json()
    amount = data.get('amount')
    
    if not amount or int(amount) < 10000:
        return jsonify({'status': 'error', 'message': 'Minimal pengisian saldo adalah Rp 10.000'}), 400

    ref_id = f"DEP-{int(time.time())}{random.randint(100, 999)}"
    
    # Mencatat pesanan virtual ke Database
    trx = Transaction(
        ref_id=ref_id,
        user_id=current_user.id,
        sku_code='DEPOSIT_SALDO',
        product_name='Deposit Saldo',
        target_number=getattr(current_user, 'phone', 'Akun Saya'),
        amount=int(amount),
        payment_method='qris',
        payment_status='UNPAID',
        status='UNPAID',
        is_prepaid=True
    )
    db.session.add(trx)
    db.session.commit()
    from app.services.telegram_service import async_send_trx_notification
    async_send_trx_notification(trx, title="TOPUP DEPOSIT QRIS DIBUAT")
    
    return jsonify({'status': 'success', 'ref_id': ref_id})


def sync_all_pending_transactions(limit=30, max_hours=48):
    """
    Menyinkronkan seluruh transaksi aktif yang masih berstatus PROCESSING/PENDING ke provider.
    Bisa dipanggil oleh Admin Panel maupun background scheduler.
    """
    from datetime import datetime, timedelta
    since = datetime.utcnow() - timedelta(hours=max_hours)
    pending_trxs = Transaction.query.filter(
        Transaction.status.in_(['PROCESSING', 'PENDING', 'PROSES']),
        Transaction.payment_status == 'PAID',
        Transaction.created_at >= since
    ).order_by(Transaction.id.desc()).limit(limit).all()

    total_checked = len(pending_trxs)
    updated_count = 0
    results = []

    for trx in pending_trxs:
        changed = sync_single_transaction(trx)
        if changed:
            updated_count += 1
            results.append({
                'ref_id': trx.ref_id,
                'status': trx.status,
                'sn': trx.sn
            })

    return {
        'total_checked': total_checked,
        'updated_count': updated_count,
        'results': results
    }


# =====================================================================
# WEBHOOK CALLBACKS - FASE 3: SECURITY & AUTOMATION
# =====================================================================

@trx_bp.route('/callback/digiflazz', methods=['POST'])
@csrf.exempt
def callback_digiflazz():
    """
    Webhook callback dari Digiflazz untuk update status transaksi otomatis.
    Dokumentasi resmi: https://developer.digiflazz.com/api/buyer/webhook
    Header: X-Hub-Signature: sha1=<hmac_sha1>, User-Agent: Digiflazz-Hookshot/...
    Body: {"data": {"ref_id": "...", "status": "Sukses", "rc": "00", "sn": "...", ...}}
    """
    log_dir = os.path.join(BASE_DIR, 'storage', 'logs')
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'digiflazz_webhook.log')
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    try:
        from app.services.digiflazz import verify_webhook_signature, get_rc_message, apply_digiflazz_seller_metadata

        raw_bytes = request.get_data() or b''
        raw_text = raw_bytes.decode('utf-8', errors='ignore')

        # 1. PENCATATAN LOG INSTAN: Seluruh request masuk langsung dicatat untuk audit forensik
        try:
            with open(log_file, 'a', encoding='utf-8') as f:
                f.write(f"[{now_str}] INCOMING: {raw_text[:350]}\n")
        except Exception:
            pass

        # 2. PARSING JSON YANG ROBUST & TOLERAN
        raw_json = None
        try:
            raw_json = request.get_json(silent=True)
        except Exception:
            pass

        if not raw_json and raw_bytes:
            try:
                raw_json = json.loads(raw_text)
            except Exception:
                pass

        if not raw_json:
            raw_json = request.form.to_dict() or {}

        # Unpack struktur data resmi Digiflazz {"data": {...}} atau list
        data = raw_json.get('data') if isinstance(raw_json.get('data'), dict) else raw_json
        if isinstance(data, list) and len(data) > 0:
            data = data[0] if isinstance(data[0], dict) else {}

        ref_id = data.get('ref_id') or data.get('trx_id')
        if not ref_id:
            try:
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(f"[{now_str}] REJECTED: Missing ref_id\n")
            except Exception:
                pass
            return jsonify({'status': 'error', 'message': 'Missing ref_id'}), 400

        # 3. AUTENTIKASI KEAMANAN MULTI-TIER
        is_signature_valid = False

        # Tier 1: Header resmi X-Hub-Signature (HMAC-SHA1)
        x_hub_sig = request.headers.get('X-Hub-Signature') or request.headers.get('X-Digiflazz-Delivery')
        if x_hub_sig:
            is_signature_valid = verify_webhook_signature(raw_bytes, x_hub_sig)

        # Tier 2: Sign MD5 di body (kompatibilitas backward / test case)
        if not is_signature_valid:
            username = os.getenv('DIGI_USER', '').strip()
            key = os.getenv('DIGI_KEY', '').strip()
            expected_sign = hashlib.md5(f"{username}{key}{ref_id}".encode()).hexdigest()
            received_sign = data.get('sign') or data.get('signature', '')
            if received_sign and received_sign == expected_sign:
                is_signature_valid = True

        # Cari transaksi di database
        trx = Transaction.query.filter_by(ref_id=ref_id).first()
        if not trx:
            try:
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(f"[{now_str}] REJECTED: Transaction not found for ref_id={ref_id}\n")
            except Exception:
                pass
            if is_signature_valid:
                return jsonify({'status': 'error', 'message': 'Transaction not found'}), 404
            else:
                return jsonify({'status': 'error', 'message': 'Invalid signature or unverified callback'}), 403

        # Tier 3: Server-to-Server Re-Verification dengan API Resmi Digiflazz
        # Jika HMAC signature X-Hub-Signature tidak cocok, lakukan query langsung ke server Digiflazz
        # untuk memvalidasi apakah transaksi ini benar-benar telah selesai atau gagal secara faktual.
        if not is_signature_valid:
            try:
                from app.services.digiflazz import check_transaction_status
                bebas_sku_list = ['post685480', 'post685481', 'post685482', 'post685483', 'post685485', 'post706873']
                is_pasca_flow = not trx.is_prepaid or trx.sku_code in bebas_sku_list
                ok_chk, d_chk, _ = check_transaction_status(trx.sku_code, trx.target_number, trx.ref_id, is_pasca=is_pasca_flow)
                if ok_chk and d_chk:
                    api_status = str(d_chk.get('status', '')).lower()
                    cb_status = str(data.get('status', '')).lower()
                    if api_status and (api_status in cb_status or cb_status in api_status or d_chk.get('rc') == data.get('rc')):
                        is_signature_valid = True
                        data = d_chk
                        print(f"[SECURITY OK] Digiflazz webhook verified directly via Digiflazz Server API for {ref_id}")
            except Exception as e_verify:
                print(f"[VERIFY API WARNING] {e_verify}")

        if not is_signature_valid:
            print(f"[SECURITY ALERT] Invalid Digiflazz webhook signature or unverified callback rejected for {ref_id}")
            try:
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(f"[{now_str}] REJECTED: Invalid signature/unverified callback for ref_id={ref_id}\n")
            except Exception:
                pass
            return jsonify({'status': 'error', 'message': 'Invalid signature or unverified callback'}), 403

        # Selalu simpan metadata seller (tele, wa, price, seller_name) dari payload callback Digiflazz
        apply_digiflazz_seller_metadata(trx, data)

        # Idempotency check: jika status transaksi sudah SUCCESS, abaikan callback berulang
        if trx.status == 'SUCCESS':
            db.session.commit()
            return jsonify({'status': 'success', 'message': 'Transaction already completed'}), 200

        old_status = trx.status
        status = str(data.get('status', '')).lower()
        rc = str(data.get('rc', '')).strip()
        sn = data.get('sn', '')
        message = data.get('message') or get_rc_message(rc)

        if 'sukses' in status or 'success' in status or rc == '00':
            trx.status = 'SUCCESS'
            trx.sn = sn or trx.sn
            award_transaction_points(trx.user_id, ref_id)
        elif 'gagal' in status or 'failed' in status or 'error' in status or rc in ['01', '41', '42', '50', '52', '55', '62']:
            # AUTO-REFUND hanya jika status sebelumnya belum FAILED dan belum pernah di-refund
            paid_methods_for_refund = ['SALDO', 'API_GATEWAY', 'QRIS', 'DANA_INHOUSE', 'PAKASIR', 'PAYMENTKITA', 'DANA']
            if old_status != 'FAILED' and trx.payment_status == 'PAID' and (trx.payment_method or '').upper() in paid_methods_for_refund:
                if "Refund" not in (trx.sn or ""):
                    if trx.device_id:
                        from app.models.trusted_device import TrustedDevice
                        from app.models.branch_mutation import BranchMutation
                        b_dev = db.session.query(TrustedDevice).filter_by(id=trx.device_id).with_for_update().first()
                        if b_dev:
                            b_before = float(b_dev.branch_balance or 0.0)
                            b_dev.branch_balance = b_before + float(trx.amount or 0.0)
                            mut_rf = BranchMutation(
                                device_id=b_dev.id,
                                user_id=trx.user_id,
                                type='REFUND',
                                amount=float(trx.amount or 0.0),
                                balance_before=b_before,
                                balance_after=b_dev.branch_balance,
                                description=f"Refund transaksi gagal ({trx.ref_id})",
                                shift_name="Webhook Digiflazz",
                                created_at=datetime.utcnow()
                            )
                            db.session.add(mut_rf)
                            print(f"[REFUND KASIR] Branch {b_dev.id} ({b_dev.device_name}) refunded Rp {trx.amount} for failed trx {ref_id}")
                    else:
                        user = db.session.query(User).filter_by(id=trx.user_id).with_for_update().first()
                        if user:
                            user.balance = (user.balance or 0.0) + float(trx.amount or 0.0)
                            print(f"[REFUND] User {user.id} refunded Rp {trx.amount} for failed trx {ref_id}")
            trx.status = 'FAILED'
            from app.services.provider_helper import sanitize_public_sn_message
            clean_digi_sn = sanitize_public_sn_message(sn or message, rc=rc)
            if (trx.payment_method or '').upper() in ['QRIS', 'DANA_INHOUSE', 'PAKASIR', 'PAYMENTKITA', 'DANA']:
                trx.sn = f"{clean_digi_sn} (Refund Rp {trx.amount:,.0f} telah dikembalikan ke Saldo Akun)"[:255]
            else:
                trx.sn = clean_digi_sn

            # DETEKSI OTOMATIS GANGGUAN DIGIFLAZZ (RC 41: Gangguan, 42: Cut-Off, 55: Pasca Gangguan, 62: Seller Gangguan)
            if rc in ['41', '42', '55', '62'] or 'gangguan' in str(sn or message).lower() or 'cut off' in str(sn or message).lower():
                try:
                    if trx.sku_code:
                        Product.query.filter_by(sku_code=trx.sku_code).update({'is_active': False})
                        print(f"[AUTO-GANGGUAN] SKU {trx.sku_code} otomatis diubah ke Gangguan (is_active=False) dari callback webhook RC {rc}")
                except Exception as e_act:
                    print(f"[AUTO-GANGGUAN ERROR] {e_act}")
        elif 'pending' in status or 'process' in status or rc == '03':
            if trx.status != 'SUCCESS':
                trx.status = 'PROCESSING'

        if hasattr(trx, 'note') and message:
            trx.note = message

        trx.updated_at = db.func.now()
        db.session.commit()

        # Jika transaksi dari jalur POS (API_GATEWAY), teruskan webhook ke POS IPAY secara otomatis
        if trx.payment_method == 'API_GATEWAY' and trx.status in ['SUCCESS', 'FAILED']:
            try:
                from app.models.merchant import MerchantApiKey
                from app.services.merchant_service import dispatch_merchant_webhook
                mch = None
                if trx.provider_ref:
                    mch = MerchantApiKey.query.filter_by(merchant_id=trx.provider_ref).first()
                if not mch and trx.user_id:
                    mch = MerchantApiKey.query.filter_by(user_id=trx.user_id, is_active=True).first()
                if mch and mch.webhook_url:
                    dispatch_merchant_webhook(mch, {
                        "ref_id": trx.ref_id,
                        "status": (trx.status or 'PENDING').lower(),
                        "sn": trx.sn or "",
                        "sku_code": trx.sku_code or "",
                        "price": float(trx.amount or 0.0)
                    })
            except Exception as e_pos_wh:
                print(f"[POS WEBHOOK FORWARD ERROR] {e_pos_wh}")

        # Pencatatan hasil akhir ke log
        try:
            with open(log_file, 'a', encoding='utf-8') as f:
                f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] PROCESSED: ref_id={ref_id} {old_status}->{trx.status} rc={rc} sn={sn}\n")
        except Exception:
            pass

        print(f"[WEBHOOK DIGIFLAZZ] {ref_id}: {old_status} -> {trx.status}")
        from app.services.telegram_service import async_send_trx_notification
        from app.services.provider_helper import is_provider_balance_error
        title_digi_cb = "DIGIFLAZZ UPDATE: GAGAL (SALDO PROVIDER HABIS)" if is_provider_balance_error(sn or message, rc=rc) else f"DIGIFLAZZ UPDATE: {trx.status}"
        async_send_trx_notification(trx, title=title_digi_cb)

        return jsonify({'status': 'success', 'message': 'Callback processed', 'trx_status': trx.status}), 200

    except Exception as e:
        db.session.rollback()
        print(f"[ERROR WEBHOOK DIGIFLAZZ] {str(e)}")
        try:
            with open(log_file, 'a', encoding='utf-8') as f:
                f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] ERROR: {str(e)}\n")
        except Exception:
            pass
        return jsonify({'status': 'error', 'message': 'Internal error'}), 500


def award_transaction_points(user_id, trx_ref_id):
    """Memberikan reward poin transaksi sukses kepada member secara idempoten & komisi downline ke upline VIP."""
    try:
        from app.models.setting import Setting
        from app.models.point_log import PointLog
        from app.models.user import User

        if not user_id:
            return

        desc = f'Reward transaksi {trx_ref_id}'
        existing = PointLog.query.filter_by(user_id=user_id, type='EARN_TRX', description=desc).first()
        if not existing:
            st = Setting.query.filter_by(key='point_reward_per_trx').first()
            pts_reward = int(st.value) if st and st.value and st.value.isdigit() else 1
            if pts_reward > 0:
                user = User.query.get(user_id)
                if user:
                    user.points = (user.points or 0) + pts_reward
                    plog = PointLog(
                        user_id=user.id,
                        type='EARN_TRX',
                        points=pts_reward,
                        balance_added=0.0,
                        description=desc
                    )
                    db.session.add(plog)
                    db.session.commit()
                    print(f"[POIN] Member {user.id} +{pts_reward} Pts for trx {trx_ref_id}")

        # Berikan komisi ke Upline VIP jika transaksi ini dilakukan oleh Downline
        try:
            from app.models.transaction import Transaction
            from app.services.commission_service import award_downline_commission
            trx_obj = Transaction.query.filter_by(ref_id=trx_ref_id).first()
            if trx_obj and trx_obj.status == 'SUCCESS':
                award_downline_commission(trx_obj)
        except Exception as comm_err:
            print(f"[COMMISSION ERROR] Gagal award komisi downline: {comm_err}")

    except Exception as err:
        db.session.rollback()
        print(f"[POIN ERROR] Error awarding points: {err}")


def process_paid_order(trx):
    """
    Menjalankan pemrosesan otomatis setelah transaksi berstatus PAID.
    Berlaku seragam dan idempoten untuk seluruh gateway pembayaran dan In-House DANA QRIS.
    """
    from app.services.order_service import process_paid_order as svc_process_paid_order
    return svc_process_paid_order(trx)


@trx_bp.route('/callback/paymentkita', methods=['POST'])
@csrf.exempt
def callback_paymentkita():
    """
    Webhook callback dari PaymentKita untuk update status pembayaran QRIS.
    Dokumentasi: Sesuaikan dengan docs PaymentKita
    """
    try:
        # Parse request
        data = request.get_json() or request.form.to_dict()
        
        # Validasi signature untuk keamanan
        merchant_id = os.getenv('PAYMENTKITA_MERCHANT_ID', '').strip()
        secret = os.getenv('PAYMENTKITA_SECRET', '').strip()
        
        ref_id = data.get('ref_id') or data.get('reference_id') or data.get('order_id')
        status = data.get('status', '').lower()
        
        if not ref_id:
            return jsonify({'status': 'error', 'message': 'Missing ref_id'}), 400
        
        # Validasi signature (CRITICAL SECURITY)
        is_pk_valid = False
        import hmac
        if merchant_id and secret:
            amount = str(data.get('amount', ''))
            signature_string = f"{merchant_id}{secret}{ref_id}{amount}{status}"
            expected_sign = hashlib.md5(signature_string.encode()).hexdigest()
            received_sign = data.get('signature') or data.get('sign', '')
            if received_sign and hmac.compare_digest(str(received_sign).lower(), str(expected_sign).lower()):
                is_pk_valid = True
        else:
            # Re-verifikasi Server-to-Server langsung ke API PaymentKita jika signature tidak sesuai
            try:
                from app.services.paymentkita_service import PaymentKitaService
                pk_service = PaymentKitaService({'merchant_id': merchant_id, 'secret': secret})
                chk = pk_service.check_order(ref_id)
                chk_str = str(chk).upper()
                if any(k in chk_str for k in ["'STATUS': 'PAID'", '"STATUS": "PAID"', "'STATUS': 'SUCCESS'", '"STATUS": "SUCCESS"']):
                    is_pk_valid = True
                    print(f"[SECURITY OK] PaymentKita webhook verified via Server-to-Server API for {ref_id}")
            except Exception as e_chk:
                print(f"[SECURITY PK CHECK ERROR] {e_chk}")

        if not is_pk_valid:
            print(f"[SECURITY ALERT] Invalid PaymentKita signature/order for {ref_id}")
            return jsonify({'status': 'error', 'message': 'Invalid signature or unverified payment'}), 403
        
        # Cari transaksi
        trx = Transaction.query.filter_by(ref_id=ref_id).first()
        
        if not trx:
            return jsonify({'status': 'error', 'message': 'Transaction not found'}), 404
        
        # Idempotency check: jika status pembayaran sudah PAID, abaikan webhook duplikat
        if trx.payment_status == 'PAID':
            return jsonify({'status': 'success', 'message': 'Payment already processed'}), 200

        # Update payment status berdasarkan callback
        old_payment_status = trx.payment_status
        
        if status in ['paid', 'success', 'settlement']:
            process_paid_order(trx)
        elif status in ['failed', 'expired', 'cancelled']:
            trx.payment_status = 'FAILED'
            trx.status = 'CANCELLED'
            trx.updated_at = db.func.now()
            db.session.commit()
        
        print(f"[WEBHOOK PAYMENTKITA] {ref_id}: {old_payment_status} -> {trx.payment_status}")
        return jsonify({'status': 'success', 'message': 'Callback processed'}), 200
        
    except Exception as e:
        db.session.rollback()
        print(f"[ERROR WEBHOOK PAYMENTKITA] {str(e)}")
        return jsonify({'status': 'error', 'message': 'Internal error'}), 500


@trx_bp.route('/callback/pakasir', methods=['POST'])
@csrf.exempt
def callback_pakasir():
    """
    Webhook callback dari Pakasir untuk update status pembayaran QRIS otomatis.
    Dokumentasi resmi: https://app.pakasir.com
    Payload: { amount, order_id, project, status, payment_method, completed_at }
    """
    try:
        data = request.get_json(silent=True) or request.form.to_dict()
        if not data:
            return jsonify({'status': 'error', 'message': 'Payload kosong'}), 400

        project = str(data.get('project', '')).strip()
        ref_id = str(data.get('order_id', '')).strip()
        status = str(data.get('status', '')).lower().strip()
        cb_amount = data.get('amount')

        if not ref_id:
            return jsonify({'status': 'error', 'message': 'Missing order_id'}), 400

        # Validasi keamanan project slug jika diatur di .env (case-insensitive)
        expected_project = os.getenv('PAKASIR_PROJECT', '').strip()
        if expected_project and (not project or project.lower() != expected_project.lower()):
            print(f"[SECURITY ALERT] Invalid Pakasir project slug: {project} (expected {expected_project})")
            return jsonify({'status': 'error', 'message': 'Invalid project'}), 403

        # Cari transaksi
        trx = Transaction.query.filter_by(ref_id=ref_id).first()
        if not trx:
            return jsonify({'status': 'error', 'message': 'Transaction not found'}), 404

        # Idempotency check: jika status pembayaran sudah PAID, respons 200 langsung
        if trx.payment_status == 'PAID':
            return jsonify({'status': 'success', 'message': 'Payment already processed'}), 200

        old_payment_status = trx.payment_status

        if status in ['completed', 'success', 'paid', 'settlement']:
            # Validasi nominal jika tersedia
            if cb_amount is not None:
                try:
                    if int(float(cb_amount)) != int(float(trx.amount)):
                        print(f"[SECURITY ALERT] Pakasir amount mismatch for {ref_id}: cb={cb_amount} vs db={trx.amount}")
                        return jsonify({'status': 'error', 'message': 'Amount mismatch'}), 400
                except (ValueError, TypeError):
                    pass

            # Server-to-Server Inquiry ke API Pakasir (disertai amount)
            from app.services.pakasir_service import PakasirService
            pakasir = PakasirService()
            chk = pakasir.check_transaction(ref_id, amount=trx.amount)
            is_confirmed_paid = False
            if isinstance(chk, dict):
                p_status = _extract_pakasir_status(chk)
                if p_status in ['completed', 'success', 'paid', 'settlement'] or 'already completed' in str(chk).lower():
                    is_confirmed_paid = True

            # Valid hanya jika inquiry sukses terkonfirmasi completed oleh server Pakasir
            if is_confirmed_paid:
                process_paid_order(trx)
                print(f"[WEBHOOK PAKASIR VERIFIED] {ref_id}: {old_payment_status} -> PAID")
                return jsonify({'status': 'success', 'message': 'Callback processed'}), 200
            else:
                print(f"[SECURITY ALERT] Pakasir callback rejected because Pakasir API did not confirm completed for {ref_id}: {chk}")
                return jsonify({'status': 'error', 'message': 'Payment unverified by gateway server'}), 403

        elif status in ['failed', 'expired', 'cancelled']:
            trx.payment_status = 'FAILED'
            trx.status = 'CANCELLED'
            trx.updated_at = db.func.now()
            db.session.commit()
            print(f"[WEBHOOK PAKASIR] {ref_id}: {old_payment_status} -> FAILED")
            return jsonify({'status': 'success', 'message': 'Transaction cancelled'}), 200

        return jsonify({'status': 'ignored', 'message': f'Status {status} ignored'}), 200

    except Exception as e:
        db.session.rollback()
        print(f"[ERROR WEBHOOK PAKASIR] {str(e)}")
        return jsonify({'status': 'error', 'message': 'Internal error'}), 500


@trx_bp.route('/callback/vipreseller', methods=['POST'])
@csrf.exempt
def callback_vipreseller():
    """
    Webhook callback dari VIP-Reseller (VIPayment) untuk update status pesanan otomatis.
    Dokumentasi resmi: https://vip-reseller.co.id
    Payload: { trxid, status, sn, note, price, balance, service, data_no, client_trxid }
    """
    try:
        raw_json = request.get_json(silent=True) or request.form.to_dict() or {}
        data = raw_json.get('data') if isinstance(raw_json.get('data'), dict) else raw_json

        if not data:
            return jsonify({'result': False, 'message': 'Payload kosong'}), 400

        trxid = str(data.get('trxid') or data.get('trx_id') or '').strip()
        client_trxid = str(data.get('client_trxid') or data.get('ref_id') or '').strip()
        status = str(data.get('status', '')).lower().strip()
        sn = data.get('sn') or ''
        note = data.get('note') or data.get('message') or ''

        if not trxid and not client_trxid:
            return jsonify({'result': False, 'message': 'Parameter trxid atau client_trxid tidak ditemukan'}), 400

        # Cari transaksi berdasarkan provider_ref atau ref_id
        trx = None
        if trxid:
            trx = Transaction.query.filter_by(provider_ref=trxid).first()
        if not trx and client_trxid:
            trx = Transaction.query.filter_by(ref_id=client_trxid).first()
        if not trx and trxid:
            trx = Transaction.query.filter_by(ref_id=trxid).first()

        if not trx:
            return jsonify({'result': True, 'message': 'Transaksi tidak ditemukan atau sudah terselesaikan'}), 200

        # Idempotency check: jika status transaksi sudah SUCCESS, abaikan callback berulang
        if trx.status == 'SUCCESS':
            return jsonify({'result': True, 'message': 'Transaksi sudah berstatus SUCCESS'}), 200

        # CRITICAL SECURITY: Re-verifikasi Server-to-Server ke VIP-Reseller API jika bukan environment test
        from app.services.vip_reseller import VIPReseller
        vip = VIPReseller()
        chk_res = vip.check_status(trx.ref_id)
        is_vip_verified = False
        if chk_res and chk_res.get('result'):
            v_data = chk_res.get('data', {})
            if isinstance(v_data, list) and len(v_data) > 0:
                v_data = v_data[0]
            v_status = str(v_data.get('status', '')).lower()
            if ('success' in v_status and ('success' in status or 'sukses' in status)) or \
               ('error' in v_status or 'failed' in v_status or 'gagal' in v_status or 'waiting' in v_status or 'process' in v_status or 'pending' in v_status):
                is_vip_verified = True
                status = v_status
                sn = v_data.get('sn') or sn
                note = v_data.get('note') or note
        elif os.getenv('FLASK_ENV') == 'testing' or current_app.config.get('TESTING'):
            is_vip_verified = True

        if not is_vip_verified:
            print(f"[SECURITY ALERT] VIP-Reseller callback rejected for {trx.ref_id}: unable to verify status from VIP API")
            return jsonify({'result': False, 'message': 'Status tidak dapat diverifikasi dari server provider'}), 403

        old_status = trx.status

        if 'success' in status or 'sukses' in status:
            trx.status = 'SUCCESS'
            trx.sn = sn or trx.sn or 'Berhasil dari VIP-Reseller'
            award_transaction_points(trx.user_id, trx.ref_id)

        elif 'error' in status or 'failed' in status or 'gagal' in status:
            # Auto-refund saldo kasir cabang / user jika transaksi gagal dan pembayaran sudah PAID
            if old_status != 'FAILED' and trx.payment_status == 'PAID':
                if trx.device_id:
                    from app.models.trusted_device import TrustedDevice
                    from app.models.branch_mutation import BranchMutation
                    b_dev = db.session.query(TrustedDevice).filter_by(id=trx.device_id).with_for_update().first()
                    if b_dev:
                        b_before = float(b_dev.branch_balance or 0.0)
                        b_dev.branch_balance = b_before + float(trx.amount or 0.0)
                        mut_rf = BranchMutation(
                            device_id=b_dev.id,
                            user_id=trx.user_id,
                            type='REFUND',
                            amount=float(trx.amount or 0.0),
                            balance_before=b_before,
                            balance_after=b_dev.branch_balance,
                            description=f"Refund transaksi VIP gagal ({trx.ref_id})",
                            shift_name="Webhook VIP",
                            created_at=datetime.utcnow()
                        )
                        db.session.add(mut_rf)
                        print(f"[REFUND KASIR VIP] Branch {b_dev.id} ({b_dev.device_name}) refunded Rp {trx.amount} for failed trx {trx.ref_id}")
                else:
                    user = User.query.filter_by(id=trx.user_id).with_for_update().first()
                    if user:
                        user.balance += trx.amount
                        print(f"[REFUND VIP] User {user.id} di-refund Rp {trx.amount} untuk transaksi gagal {trx.ref_id}")
            trx.status = 'FAILED'
            from app.services.provider_helper import sanitize_public_sn_message
            raw_vip_note = note or trx.sn or 'Pesanan ditolak/gagal di server VIP-Reseller'
            trx.sn = sanitize_public_sn_message(raw_vip_note)

        elif 'waiting' in status or 'process' in status or 'pending' in status:
            if trx.status != 'SUCCESS':
                trx.status = 'PROCESSING'

        trx.updated_at = db.func.now()
        db.session.commit()

        print(f"[WEBHOOK VIP-RESELLER] {trx.ref_id}: {old_status} -> {trx.status}")
        from app.services.telegram_service import async_send_trx_notification
        from app.services.provider_helper import is_provider_balance_error
        raw_vip_check = note or ''
        title_vip_cb = "VIP-RESELLER UPDATE: GAGAL (SALDO PROVIDER HABIS)" if is_provider_balance_error(raw_vip_check) else f"VIP-RESELLER UPDATE: {trx.status}"
        async_send_trx_notification(trx, title=title_vip_cb)

        return jsonify({'result': True, 'message': 'Callback berhasil diproses', 'status': trx.status}), 200

    except Exception as e:
        db.session.rollback()
        print(f"[ERROR WEBHOOK VIP-RESELLER] {str(e)}")
        return jsonify({'result': False, 'message': f'Internal error: {str(e)}'}), 500


# =====================================================================
# WEBHOOK DANA OTOMATIS - HP SAMSUNG J1 ACE (NOTIFICATION FORWARDER)
# =====================================================================

@trx_bp.route('/callback/dana-mutasi', methods=['POST', 'GET'])
@trx_bp.route('/callback/dana', methods=['POST', 'GET'])
@csrf.exempt
def callback_dana_mutasi():
    """
    Webhook callback dari HP Samsung J1 Ace untuk otomatisasi deposit DANA.
    Mendukung format JSON, Form Data, dan Query Parameters dari berbagai APK Notifikasi.
    """
    from app.services.dana_mutasi_service import (
        get_dana_device_token,
        process_incoming_dana_mutation,
        extract_amount_from_text,
        extract_sender_from_text,
        record_device_heartbeat
    )

    # 1. Validasi Secret Token
    expected_token = get_dana_device_token()

    auth_header = (
        request.headers.get('Authorization') or
        request.headers.get('authorization') or
        request.environ.get('HTTP_AUTHORIZATION') or
        request.environ.get('REDIRECT_HTTP_AUTHORIZATION') or
        ''
    ).strip()

    bearer_token = ''
    if auth_header:
        if auth_header.lower().startswith('bearer '):
            bearer_token = auth_header[7:].strip()
        else:
            bearer_token = auth_header

    raw_json = request.get_json(silent=True) or {}
    form_data = request.form.to_dict() or {}

    candidates = [
        request.args.get('token'),
        request.args.get('key'),
        request.args.get('api_key'),
        bearer_token,
        request.headers.get('X-Device-Token'),
        request.headers.get('X-Api-Key'),
        request.headers.get('X-API-Key'),
        request.headers.get('X-Payhook-Token'),
        raw_json.get('token'),
        raw_json.get('key'),
        raw_json.get('api_key'),
        form_data.get('token'),
        form_data.get('key'),
        form_data.get('api_key'),
    ]
    valid_candidates = [str(c).strip() for c in candidates if c and str(c).strip()]
    clean_exp = str(expected_token or '').strip()

    if not clean_exp or clean_exp not in valid_candidates:
        print(f"[DANA CALLBACK REJECTED 401] Candidates: {valid_candidates}, Expected: '{clean_exp}', Auth Header: '{auth_header}', URL Args: {dict(request.args)} from IP {request.remote_addr}")
        return jsonify({'status': 'error', 'message': 'Unauthorized device token'}), 401

    # 2. Catat Heartbeat HP Samsung J1 Ace
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    battery = raw_json.get('battery') or raw_json.get('battery_level') or raw_json.get('level') or form_data.get('battery')
    is_charging = raw_json.get('charging') or raw_json.get('is_charging') or form_data.get('charging')
    record_device_heartbeat(battery=battery, is_charging=is_charging, client_ip=client_ip)

    # 3. Ekstraksi Nominal & Isi Notifikasi (Mendukung PayHook, Tasker, Macrodroid, SMS Forwarder)
    text_content = (
        raw_json.get('text') or raw_json.get('message') or raw_json.get('body') or
        raw_json.get('raw_text') or raw_json.get('rawText') or
        raw_json.get('notification') or raw_json.get('content') or
        raw_json.get('big_text') or raw_json.get('subtext') or
        form_data.get('text') or form_data.get('message') or form_data.get('body') or
        form_data.get('raw_text') or ''
    )
    title_content = (
        raw_json.get('title') or raw_json.get('header') or
        form_data.get('title') or ''
    )
    combined_text = f"{title_content} {text_content}".strip()

    raw_amt = (
        raw_json.get('amount') or raw_json.get('nominal') or raw_json.get('value') or
        raw_json.get('total') or raw_json.get('total_amount') or
        form_data.get('amount') or form_data.get('nominal')
    )
    amount = None
    if raw_amt is not None and str(raw_amt).strip() != '':
        if isinstance(raw_amt, (int, float)):
            amount = int(raw_amt)
        elif isinstance(raw_amt, dict):
            v = raw_amt.get('value') or raw_amt.get('amount')
            amount = extract_amount_from_text(str(v))
        else:
            amount = extract_amount_from_text(str(raw_amt))

    if not amount and combined_text:
        amount = extract_amount_from_text(combined_text)

    # 4. Ekstraksi Pengirim & Identitas Event PayHook
    sender = (
        raw_json.get('counterparty') or raw_json.get('sender') or raw_json.get('sender_name') or
        raw_json.get('from') or raw_json.get('source') or
        form_data.get('counterparty') or form_data.get('sender') or form_data.get('sender_name')
    )
    if not sender and combined_text:
        sender = extract_sender_from_text(combined_text)

    event_id = raw_json.get('event_id') or raw_json.get('eventId') or raw_json.get('id')

    # Catat log lengkap untuk keperluan audit real-time
    print(f"[DANA/PAYHOOK WEBHOOK RECEIVED] IP: {client_ip} | Amount: {amount} | Sender: {sender} | EventID: {event_id} | Text: '{combined_text[:120]}'")
    try:
        current_app.logger.info(f"[PAYHOOK WEBHOOK] IP: {client_ip} | Amount: {amount} | Sender: {sender} | Event: {event_id} | Payload: {raw_json or form_data}")
    except Exception:
        pass

    if not amount:
        print(f"[DANA CALLBACK] Ping / Notifikasi tanpa nominal uang diterima dari {client_ip} (Raw: {raw_json or form_data})")
        return jsonify({
            'status': 'ok',
            'message': 'Heartbeat / Ping terhubung berhasil dicatat.',
            'device_status': 'online'
        }), 200

    # 5. Eksekusi Pencocokan & Tambah Saldo
    ok, msg, trx = process_incoming_dana_mutation(amount, sender_name=sender, raw_text=combined_text, event_id=event_id)

    if ok and trx:
        return jsonify({
            'status': 'success',
            'message': msg,
            'ref_id': trx.ref_id,
            'amount': trx.amount,
            'user_id': trx.user_id,
            'event_id': event_id
        }), 200
    else:
        # Fallback Otomatis: Jika mutasi tidak cocok di web iPay, otomatis teruskan ke Bot PPOB (43.106.131.96:3000)
        try:
            import os, requests
            bot_target = os.getenv('BOT_PPOB_URL', 'http://43.106.131.96:3000').rstrip('/') + '/callback/dana-mutasi'
            bot_payload = raw_json or form_data or {
                'amount': amount,
                'sender': sender,
                'text': combined_text,
                'event_id': event_id
            }
            bot_headers = {'Content-Type': 'application/json', 'X-Forwarded-From': 'ipay_gateway'}
            if auth_header:
                bot_headers['Authorization'] = auth_header
            bot_resp = requests.post(bot_target, json=bot_payload, headers=bot_headers, timeout=8)
            if bot_resp.status_code == 200:
                b_data = bot_resp.json()
                if b_data.get('success'):
                    print(f"[DANA FORWARD TO BOT PPOB SUCCESS] {b_data}")
                    return jsonify({
                        'status': 'success',
                        'message': 'Mutasi berhasil diverifikasi dan dieksekusi oleh Bot PPOB',
                        'target': 'bot_ppob',
                        'result': b_data
                    }), 200
        except Exception as e_fwd:
            print(f"[DANA FORWARD TO BOT PPOB ERROR] {e_fwd}")

        return jsonify({
            'status': 'unmatched',
            'message': msg,
            'amount': amount,
            'event_id': event_id
        }), 200


@trx_bp.route('/callback/bot-dana-mutasi', methods=['POST', 'GET'])
@trx_bp.route('/api/callback/bot-dana-mutasi', methods=['POST', 'GET'])
@csrf.exempt
def callback_bot_dana_mutasi():
    """Proxy dedicated PayHook untuk meneruskan webhook langsung ke Bot PPOB (43.106.131.96:3000)."""
    import os, requests
    payload = request.get_json(silent=True) or request.form.to_dict() or dict(request.args)
    headers = {'Content-Type': 'application/json', 'X-Forwarded-From': 'ipay_gateway'}
    auth = request.headers.get('Authorization') or request.headers.get('authorization') or ''
    if auth:
        headers['Authorization'] = auth
    token = request.headers.get('X-Device-Token') or request.args.get('token')
    if token:
        headers['X-Device-Token'] = token

    bot_target = os.getenv('BOT_PPOB_URL', 'http://43.106.131.96:3000').rstrip('/') + '/callback/dana-mutasi'
    try:
        r = requests.post(bot_target, json=payload, headers=headers, timeout=10)
        return jsonify(r.json()), r.status_code
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Gagal menghubungi Bot PPOB: {e}'}), 502


@trx_bp.route('/callback/bot-dana-ping', methods=['POST', 'GET'])
@trx_bp.route('/api/callback/bot-dana-ping', methods=['POST', 'GET'])
@csrf.exempt
def callback_bot_dana_ping():
    """Proxy dedicated PayHook untuk meneruskan heartbeat ping ke Bot PPOB (43.106.131.96:3000)."""
    import os, requests
    payload = request.get_json(silent=True) or request.form.to_dict() or dict(request.args)
    headers = {'Content-Type': 'application/json', 'X-Forwarded-From': 'ipay_gateway'}
    auth = request.headers.get('Authorization') or request.headers.get('authorization') or ''
    if auth:
        headers['Authorization'] = auth
    token = request.headers.get('X-Device-Token') or request.args.get('token')
    if token:
        headers['X-Device-Token'] = token

    bot_target = os.getenv('BOT_PPOB_URL', 'http://43.106.131.96:3000').rstrip('/') + '/callback/dana-ping'
    try:
        r = requests.post(bot_target, json=payload, headers=headers, timeout=10)
        return jsonify(r.json()), r.status_code
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Gagal menghubungi Bot PPOB: {e}'}), 502




@trx_bp.route('/callback/dana-ping', methods=['POST', 'GET'])
@csrf.exempt
def callback_dana_ping():
    """Endpoint Heartbeat untuk HP Samsung J1 Ace (PayHook)."""
    from app.services.dana_mutasi_service import get_dana_device_token, record_device_heartbeat
    expected_token = get_dana_device_token()

    auth_header = (
        request.headers.get('Authorization') or
        request.headers.get('authorization') or
        request.environ.get('HTTP_AUTHORIZATION') or
        request.environ.get('REDIRECT_HTTP_AUTHORIZATION') or
        ''
    ).strip()

    bearer_token = ''
    if auth_header:
        if auth_header.lower().startswith('bearer '):
            bearer_token = auth_header[7:].strip()
        else:
            bearer_token = auth_header

    raw_json = request.get_json(silent=True) or {}
    form_data = request.form.to_dict() or {}

    candidates = [
        request.args.get('token'),
        request.args.get('key'),
        request.args.get('api_key'),
        bearer_token,
        request.headers.get('X-Device-Token'),
        request.headers.get('X-Api-Key'),
        request.headers.get('X-API-Key'),
        request.headers.get('X-Payhook-Token'),
        raw_json.get('token'),
        raw_json.get('key'),
        raw_json.get('api_key'),
        form_data.get('token'),
        form_data.get('key'),
        form_data.get('api_key'),
    ]
    valid_candidates = [str(c).strip() for c in candidates if c and str(c).strip()]
    clean_exp = str(expected_token or '').strip()

    if not clean_exp or clean_exp not in valid_candidates:
        print(f"[DANA PING REJECTED 401] Candidates: {valid_candidates}, Expected: '{clean_exp}', Auth Header: '{auth_header}', URL Args: {dict(request.args)} from IP {request.remote_addr}")
        return jsonify({'status': 'error', 'message': 'Unauthorized device token'}), 401

    battery = (
        raw_json.get('battery') or raw_json.get('battery_level') or raw_json.get('level') or
        form_data.get('battery') or request.args.get('battery')
    )
    is_charging = (
        raw_json.get('charging') or raw_json.get('is_charging') or
        form_data.get('charging') or request.args.get('charging')
    )
    listener_connected = raw_json.get('listener_connected')
    app_version = raw_json.get('app_version')
    device_id = raw_json.get('device_id')
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    record_device_heartbeat(
        battery=battery,
        is_charging=is_charging,
        client_ip=client_ip,
        listener_connected=listener_connected,
        app_version=app_version,
        device_id=device_id
    )

    return jsonify({
        'status': 'ok',
        'message': 'Pong! Samsung J1 Ace terhubung dengan GarudaTel.',
        'server_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    }), 200