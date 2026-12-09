from werkzeug.security import generate_password_hash, check_password_hash
from flask_login import login_required, current_user
from flask import Blueprint, render_template, request, jsonify, flash, redirect, url_for, session, send_from_directory
from app.models.product import Product
from app.extensions import db, csrf, limiter
from sqlalchemy import or_
from datetime import datetime, timedelta
import os
from app.services.tier_service import (
    get_user_product_price,
    process_subscription_upgrade,
    get_tier_settings,
    ensure_user_referral_code
)
from app.services.commission_service import (
    get_vip_downline_stats,
    claim_monthly_commission
)

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

user_bp = Blueprint('user', __name__)

def format_product_dict(prod, user, provider_tag=None, extra=None):
    """Memformat produk ke bentuk dict dengan harga dinamis sesuai tier pengguna (Member, Reseller, VIP)."""
    u_price = get_user_product_price(user, prod)
    p_tag = provider_tag or (prod.brand or '').replace('VIP-', '').strip().upper()
    d = {
        'kode_produk': prod.sku_code,
        'sku_code': prod.sku_code,
        'nama_produk': prod.name,
        'name': prod.name,
        'harga': u_price,
        'sell_price': u_price,
        'normal_price': float(prod.sell_price or 0.0),
        'is_discounted': u_price < float(prod.sell_price or 0.0),
        'provider': p_tag,
        'brand': (prod.brand or '').replace('VIP-', '').strip().upper(),
        'is_active': bool(prod.is_active),
        'description': getattr(prod, 'description', '') or ''
    }
    if extra:
        d.update(extra)
    return d

def get_user_notifications(user_id=None):
    from app.models.notification import Notification, NotificationRead
    from app.models.support_ticket import SupportTicket
    from sqlalchemy import or_
    from datetime import datetime, timedelta
    from flask import session
    import re

    # 1. Batas umur notifikasi: HANYA yang berumur kurang dari 5 hari (< 5 hari)
    cutoff_5d = datetime.utcnow() - timedelta(days=5)

    base_query = Notification.query.filter(Notification.created_at >= cutoff_5d)

    if user_id:
        raw_notifs = base_query.filter(
            or_(Notification.target_user_id == None, Notification.target_user_id == user_id)
        ).order_by(Notification.created_at.desc()).limit(100).all()
        read_ids = {r.notification_id for r in NotificationRead.query.filter_by(user_id=user_id).all()}
    else:
        raw_notifs = base_query.filter(
            Notification.target_user_id == None
        ).order_by(Notification.created_at.desc()).limit(100).all()
        guest_read_list = session.get('guest_read_notif_ids', [])
        read_ids = set(guest_read_list) if isinstance(guest_read_list, list) else set()

    # 2. Filter khusus Balasan CS & Notifikasi Tiket Bantuan:
    # Hanya tampilkan jika tiket terkait masih berstatus OPEN atau PROCESS (sedang diproses).
    # Tiket yang berstatus RESOLVED, CLOSED, atau selesai TIDAK ditampilkan.
    ticket_notifs_map = {}  # notif.id -> ticket_number
    ticket_numbers_to_fetch = set()

    for n in raw_notifs:
        title_text = n.title or ''
        title_lower = title_text.lower()
        link_lower = (n.link or '').lower()
        msg_text = n.message or ''

        is_ticket_notif = (
            'tiket' in title_lower or 
            'balasan cs' in title_lower or 
            'update tiket' in title_lower or 
            'bantuan' in link_lower
        )

        if is_ticket_notif:
            # Cari nomor tiket di judul, link, atau pesan
            combined_search_str = f"{title_text} {link_lower} {msg_text[:100]}"
            m = re.search(r'(CS-\d{8}-\d+)', combined_search_str, re.IGNORECASE)
            if not m:
                m = re.search(r'#([A-Za-z0-9_-]+)', title_text)
            if m:
                t_num = m.group(1).strip().upper()
                ticket_notifs_map[n.id] = t_num
                ticket_numbers_to_fetch.add(t_num)
                ticket_numbers_to_fetch.add(t_num.lstrip('#'))
            else:
                ticket_notifs_map[n.id] = None

    active_ticket_status_map = {}
    if ticket_numbers_to_fetch:
        tickets = SupportTicket.query.filter(
            or_(
                SupportTicket.ticket_number.in_(list(ticket_numbers_to_fetch)),
                SupportTicket.ticket_number.in_([num.lstrip('#') for num in ticket_numbers_to_fetch])
            )
        ).all()
        allowed_statuses = {'OPEN', 'PROCESS', 'PROSES', 'DIPROSES'}
        for t in tickets:
            st_clean = (t.status or '').strip().upper()
            if st_clean in allowed_statuses:
                num_clean = (t.ticket_number or '').strip().upper()
                active_ticket_status_map[num_clean] = st_clean
                active_ticket_status_map[num_clean.lstrip('#')] = st_clean

    notifs = []
    for n in raw_notifs:
        if n.id in ticket_notifs_map:
            t_num = ticket_notifs_map[n.id]
            # Jika tiket teridentifikasi dan statusnya masih aktif (OPEN atau PROCESS), sertakan
            if t_num and (t_num in active_ticket_status_map or t_num.lstrip('#') in active_ticket_status_map):
                n.ticket_status = active_ticket_status_map.get(t_num) or active_ticket_status_map.get(t_num.lstrip('#'))
                notifs.append(n)
            # Jika tiket sudah selesai (RESOLVED / CLOSED) atau tidak aktif, abaikan / jangan tampilkan
        else:
            # Notifikasi non-tiket (promo, pengumuman, sistem), sertakan jika lolos batas 5 hari
            notifs.append(n)

    unread_count = sum(1 for n in notifs if n.id not in read_ids)
    return notifs, unread_count, read_ids

@user_bp.route('/')
@user_bp.route('/dashboard')
def dashboard():
    from app.services.setting_service import is_vip_reseller_enabled
    cat_query = db.session.query(Product.category).filter(Product.is_active==True)
    if not is_vip_reseller_enabled():
        cat_query = cat_query.filter(~Product.brand.ilike('VIP-%'))
    raw_categories = cat_query.distinct().all()
    categories = [c[0] for c in raw_categories if c[0]]
    kategori_utama = [c for c in categories if c in ['Pulsa', 'Data', 'E-Money', 'PLN', 'Games']]
    kategori_lainnya = [c for c in categories if c not in kategori_utama]
    if not kategori_utama:
        kategori_utama = categories[:6]
        kategori_lainnya = categories[6:]

    user_id = current_user.id if current_user.is_authenticated else None
    notifications, unread_notif_count, read_ids = get_user_notifications(user_id)

    recent_transactions = []
    if current_user.is_authenticated:
        from app.models.transaction import Transaction
        recent_transactions = Transaction.query.filter_by(user_id=current_user.id).order_by(Transaction.created_at.desc()).limit(15).all()

    active_banners = []
    try:
        from app.models.banner import Banner
        active_banners = Banner.query.filter_by(is_active=True).order_by(Banner.id.desc()).all()
    except Exception:
        active_banners = []

    return render_template('user/dashboard.html',
                           kategori_utama=kategori_utama,
                           kategori_lainnya=kategori_lainnya,
                           notifications=notifications,
                           unread_notif_count=unread_notif_count,
                           read_ids=read_ids,
                           recent_transactions=recent_transactions,
                           banners=active_banners)

@user_bp.route('/login')
def login():
    """Arahkan akses /login langsung ke halaman profil & autentikasi pengguna."""
    if current_user.is_authenticated:
        return redirect(url_for('user.dashboard'))
    return redirect(url_for('user.profil'))

@user_bp.route('/register')
def register():
    """Arahkan akses /register langsung ke form pendaftaran di profil dengan membawa kode ref."""
    ref = request.args.get('ref', '').strip()
    if ref:
        session['upline_ref'] = ref
    if current_user.is_authenticated:
        return redirect(url_for('user.dashboard'))
    param = f"?action=register{('&ref=' + ref) if ref else ''}"
    return redirect(f"/profil{param}")


# ==========================================
# RUTE KATEGORI (REWRITE - BERSIH & PRESISI)
# ==========================================
@user_bp.route('/kategori/tv')
def kategori_tv_index():
    kondisi_tv = (
        (
            Product.category.ilike('%tv%') | 
            Product.category.ilike('%parabola%') |
            Product.brand.ilike('%k-vision%') | 
            Product.brand.ilike('%kvision%') |
            Product.brand.ilike('%nex parabola%') | 
            Product.brand.ilike('%transvision%') | 
            Product.brand.ilike('%matrix%') | 
            Product.brand.ilike('%tanaka%') | 
            Product.brand.ilike('%orange tv%') |
            Product.brand.ilike('%vision plus%') |
            Product.brand.ilike('%wetv%')
        ) &
        ~Product.category.ilike('%game%') &
        ~Product.brand.ilike('%razer%') &
        ~Product.name.ilike('%ragnarok%')
    )
    
    from app.services.setting_service import is_vip_reseller_enabled
    if not is_vip_reseller_enabled():
        kondisi_tv = kondisi_tv & ~Product.brand.ilike('VIP-%')
    
    db_products = Product.query.filter(kondisi_tv).order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
    
    produk_final = []
    for prod in db_products:
        b = (prod.brand or '').replace('VIP-', '').strip().upper()
        if 'K-VISION' in b or 'KVISION' in b or 'GOL' in b:
            tag = 'K-VISION'
        elif 'NEX' in b:
            tag = 'NEX PARABOLA'
        elif 'TRANS' in b:
            tag = 'TRANSVISION'
        elif 'MATRIX' in b:
            tag = 'MATRIX'
        elif 'TANAKA' in b:
            tag = 'TANAKA'
        elif 'ORANGE' in b:
            tag = 'ORANGE TV'
        elif 'VISION' in b:
            tag = 'VISION+'
        elif 'WETV' in b:
            tag = 'WETV'
        else:
            tag = b if b else 'TV'

        produk_final.append(format_product_dict(prod, current_user, provider_tag=tag, extra={'brand': b}))
        
    return render_template('user/tv_index.html', products=produk_final, title='TV BERLANGGANAN')

@user_bp.route('/kategori/tv/<provider_id>')
def kategori_tv_detail(provider_id):
    from flask import redirect
    return redirect('/kategori/tv')

def kategori_pascabayar_view(active_sub='pdam'):
    """Halaman khusus PPOB & Tagihan Pascabayar (PDAM, BPJS, PLN Pasca, PBB, dll)."""
    from app.services.pascabayar_service import PASCABAYAR_BRANDS, seed_pascabayar_products

    kondisi_pasca = (
        (Product.category.ilike('%pascabayar%')) | 
        (Product.category.ilike('%pasca%')) | 
        (Product.category.ilike('%tagihan%')) |
        (Product.brand.in_(PASCABAYAR_BRANDS))
    )
    
    from app.services.setting_service import is_vip_reseller_enabled
    if not is_vip_reseller_enabled():
        kondisi_pasca = kondisi_pasca & ~Product.brand.ilike('VIP-%')
    
    db_products = Product.query.filter(kondisi_pasca).order_by(Product.is_active.desc(), Product.name.asc()).all()
    if not db_products:
        seed_pascabayar_products()
        db_products = Product.query.filter(kondisi_pasca).order_by(Product.is_active.desc(), Product.name.asc()).all()
    
    pdam_list = []
    bpjs_list = []
    pln_list = []
    pbb_list = []
    other_list = []
    
    for prod in db_products:
        name_u = (prod.name or '').upper()
        brand_u = (prod.brand or '').upper()
        
        # Skip E-Money bebas nominal dari PPOB tagihan (karena sudah ada di emoney.html)
        if 'BEBAS' in name_u and ('DANA' in name_u or 'GOPAY' in name_u or 'OVO' in name_u or 'SHOPEE' in name_u or 'LINKAJA' in name_u):
            continue
            
        p_dict = format_product_dict(prod, current_user)
        
        if 'PDAM' in brand_u or 'PDAM' in name_u or 'AIR' in name_u:
            pdam_list.append(p_dict)
        elif 'BPJS' in brand_u or 'BPJS' in name_u:
            bpjs_list.append(p_dict)
        elif 'PLN' in brand_u or 'PLN' in name_u or 'NONTAGLIS' in name_u:
            pln_list.append(p_dict)
        elif 'PBB' in brand_u or 'PBB' in name_u or 'PAJAK' in name_u:
            pbb_list.append(p_dict)
        else:
            other_list.append(p_dict)
            
    # Tentukan tab default
    sub_clean = (active_sub or 'pdam').lower().strip()
    if sub_clean in ['bpjs']:
        init_tab = 'bpjs'
    elif sub_clean in ['pln', 'listrik']:
        init_tab = 'pln'
    elif sub_clean in ['pbb', 'pajak']:
        init_tab = 'pbb'
    elif sub_clean in ['other', 'lainnya', 'tagihan']:
        init_tab = 'other' if other_list else 'pdam'
    else:
        init_tab = 'pdam'
        
    from app.services.digiflazz import is_pln_cutoff_time
    user_balance = float(current_user.balance) if current_user.is_authenticated and hasattr(current_user, 'balance') else 0.0
    return render_template(
        'user/pascabayar.html',
        pdam_products=pdam_list,
        bpjs_products=bpjs_list,
        pln_products=pln_list,
        pbb_products=pbb_list,
        other_products=other_list,
        active_tab=init_tab,
        user_balance=user_balance,
        is_pln_cutoff=is_pln_cutoff_time(),
        title='TAGIHAN PPOB & PASCABAYAR'
    )

@user_bp.route('/kategori/pascabayar')
@user_bp.route('/kategori/pdam')
@user_bp.route('/kategori/bpjs')
@user_bp.route('/kategori/pbb')
@user_bp.route('/kategori/ppob')
@user_bp.route('/kategori/tagihan')
def rute_kategori_pascabayar():
    req_path = request.path.lower()
    if 'bpjs' in req_path:
        sub = 'bpjs'
    elif 'pbb' in req_path:
        sub = 'pbb'
    elif 'pln' in req_path:
        sub = 'pln'
    else:
        sub = 'pdam'
    return kategori_pascabayar_view(active_sub=sub)


def _classify_emoney_provider(prod):
    """Memetakan produk E-Money/E-Wallet menjadi metadata provider yang rapi & akurat."""
    import re
    name_upper = (prod.name or '').upper()
    brand_upper = (prod.brand or '').replace('VIP-', '').strip().upper()
    combined = f"{brand_upper} {name_upper}"

    def _meta(slug, name, tag, priority, color, bg, short, is_phone=True,
              input_label=None, input_placeholder=None, icon_type='badge'):
        return {
            'slug': slug,
            'name': name,
            'tag': tag,
            'priority': priority,
            'color': color,
            'bg': bg,
            'short': short,
            'is_phone': is_phone,
            'input_label': input_label or f'Nomor HP Akun {name}',
            'input_placeholder': input_placeholder or ('Contoh: 081234567890' if is_phone else 'Masukkan nomor kartu / ID tujuan'),
            'icon_type': icon_type,
        }

    if 'DANA' in brand_upper or 'DANA ' in name_upper or ' DANA' in name_upper or name_upper.startswith('DANA'):
        return _meta('dana', 'DANA', 'DANA', 1, '#118EEA', '#EBF6FF', 'DANA', True)
    if ('GO PAY' in combined or 'GOPAY' in combined or 'GOJEK' in combined) and 'DRIVER' in combined:
        return _meta('gopay-driver', 'GoPay Driver', 'GOPAY DRIVER', 6, '#00AA13', '#E8F9EE', 'Driver', True)
    if 'GO PAY' in combined or 'GOPAY' in combined or 'GOJEK' in combined:
        return _meta('gopay', 'GoPay', 'GOPAY', 2, '#00AED6', '#E6F8FC', 'GoPay', True)
    if 'OVO' in brand_upper or 'OVO' in name_upper:
        return _meta('ovo', 'OVO', 'OVO', 3, '#4C3494', '#F3EFFC', 'OVO', True)
    if 'SHOPEE' in combined:
        return _meta('shopeepay', 'ShopeePay', 'SHOPEEPAY', 4, '#EE4D2D', '#FEF0EC', 'SPay', True)
    if 'LINKAJA' in combined or 'LINK AJA' in combined:
        return _meta('linkaja', 'LinkAja', 'LINKAJA', 5, '#E31E24', '#FDECEC', 'LinkAja', True)
    if 'GRAB' in combined and 'DRIVER' in combined:
        return _meta('grab-driver', 'Grab Driver', 'GRAB DRIVER', 8, '#00B14F', '#E7F9EE', 'GrabD', True)
    if 'GRAB' in combined:
        return _meta('grab', 'Grab', 'GRAB', 7, '#00B14F', '#E7F9EE', 'Grab', True)
    if 'MAXIM' in combined:
        return _meta('maxim', 'Maxim', 'MAXIM', 9, '#D97706', '#FEF7E6', 'maxim', False,
                     input_label='ID Akun / Nomor HP Maxim', input_placeholder='Contoh: 12345678 atau 0812xxx')
    if 'ISAKU' in combined or 'I.SAKU' in combined or 'I-SAKU' in combined:
        return _meta('isaku', 'i.saku', 'ISAKU', 10, '#0066B3', '#E8F3FC', 'i.saku', True)
    if 'ASTRAPAY' in combined or 'ASTRA PAY' in combined:
        return _meta('astrapay', 'AstraPay', 'ASTRAPAY', 11, '#004C97', '#E8F1FA', 'Astra', True)
    if 'KASPRO' in combined:
        return _meta('kaspro', 'KasPro', 'KASPRO', 12, '#0D9488', '#E6FAF7', 'KasPro', True)
    if 'DOKU' in combined:
        return _meta('doku', 'DOKU', 'DOKU', 13, '#E11D48', '#FDECEF', 'DOKU', True)
    if 'SAKUKU' in combined:
        return _meta('sakuku', 'Sakuku', 'SAKUKU', 14, '#0060AF', '#E8F2FB', 'Sakuku', True)
    if 'MANDIRI' in combined or 'E-TOLL' in combined or 'ETOLL' in combined:
        return _meta('mandiri-etoll', 'Mandiri e-Toll', 'MANDIRI E-TOLL', 15, '#003D79', '#EBF1F8', 'e-Toll', False,
                     input_label='Nomor Kartu Mandiri e-Money / e-Toll', input_placeholder='Contoh: 6032981234567890')
    if 'BRIZZI' in combined:
        return _meta('brizzi', 'BRI Brizzi', 'BRI BRIZZI', 16, '#00529C', '#E8F2FA', 'BRIZZI', False,
                     input_label='Nomor Kartu BRI Brizzi', input_placeholder='Contoh: 6013501234567890')
    if 'TAPCASH' in combined or 'TAP CASH' in combined:
        return _meta('tapcash', 'TapCash BNI', 'TAPCASH BNI', 17, '#EA580C', '#FFF1E8', 'TapCash', False,
                     input_label='Nomor Kartu BNI TapCash', input_placeholder='Contoh: 7546123456789012')
    if 'FLAZZ' in combined:
        return _meta('flazz', 'BCA Flazz', 'BCA FLAZZ', 18, '#1D4ED8', '#EEF3FF', 'Flazz', False,
                     input_label='Nomor Kartu BCA Flazz', input_placeholder='Contoh: 6013501234567890')
    if 'MTIX' in combined or 'M-TIX' in combined or 'TIX ID' in combined:
        return _meta('mtix', 'M-Tix', 'M-TIX', 19, '#0F766E', '#E6F7F5', 'M-Tix', True)

    fallback_label = (brand_upper or 'E-MONEY').title()
    fallback_slug = re.sub(r'[^a-z0-9]+', '-', fallback_label.lower()).strip('-') or 'e-money'
    short_txt = fallback_label[:6]
    return _meta(fallback_slug, fallback_label, brand_upper or 'E-MONEY', 99, '#00877a', '#E6F7F5', short_txt, True)


def _get_emoney_catalog(vip_enabled):
    """Mengambil seluruh produk E-Money/E-Wallet aktif beserta ringkasan provider."""
    kondisi_emoney = (
        (
            Product.category.ilike('%e-money%') |
            Product.category.ilike('%emoney%') |
            Product.category.ilike('%wallet%') |
            Product.brand.in_(['DANA', 'OVO', 'SHOPEE PAY', 'GO PAY', 'E-MONEY', 'LINKAJA']) |
            Product.name.ilike('DANA %') |
            Product.name.ilike('% DANA %') |
            Product.name.ilike('%gopay%') |
            Product.name.ilike('%go pay%') |
            Product.name.ilike('%ovo%') |
            Product.name.ilike('%shopee%') |
            Product.name.ilike('%linkaja%')
        ) &
        ~Product.name.ilike('%perdana%') &
        ~Product.category.ilike('%perdana%')
    )
    if not vip_enabled:
        kondisi_emoney = kondisi_emoney & ~Product.brand.ilike('VIP-%') & ~Product.name.ilike('%[VIP]%')

    db_products = Product.query.filter(
        kondisi_emoney
    ).order_by(Product.is_active.desc(), Product.sell_price.asc()).all()

    providers_map = {}
    all_products = []

    for prod in db_products:
        if getattr(prod, 'last_sync_status', None) == 'OMITTED':
            continue
        meta = _classify_emoney_provider(prod)
        slug = meta['slug']
        name_upper = (prod.name or '').upper()
        brand_upper = (prod.brand or '').replace('VIP-', '').strip().upper()
        is_bebas = 'BEBAS' in name_upper
        sub_tag = 'Bebas Nominal' if is_bebas else 'Top Up'

        formatted = format_product_dict(prod, current_user, provider_tag=meta['tag'], extra={
            'sub_tag': sub_tag,
            'is_bebas': is_bebas,
            'brand': brand_upper,
            'provider_slug': slug,
        })
        all_products.append(formatted)

        if slug not in providers_map:
            providers_map[slug] = {
                **meta,
                'total_count': 0,
                'active_count': 0,
                'products': [],
            }
        providers_map[slug]['total_count'] += 1
        if prod.is_active:
            providers_map[slug]['active_count'] += 1
        providers_map[slug]['products'].append(formatted)

    providers_list = sorted(
        providers_map.values(),
        key=lambda p: (0 if p['active_count'] > 0 else 1, p['priority'], p['name'])
    )
    return providers_list, providers_map, all_products


@user_bp.route('/kategori/emoney/<provider_slug>')
@user_bp.route('/kategori/e-money/<provider_slug>')
@user_bp.route('/kategori/e-wallet/<provider_slug>')
def kategori_emoney_provider(provider_slug):
    from app.services.setting_service import is_vip_reseller_enabled
    vip_enabled = is_vip_reseller_enabled()
    slug_clean = (provider_slug or '').strip().lower()
    providers_list, providers_map, _ = _get_emoney_catalog(vip_enabled)

    selected = providers_map.get(slug_clean)
    if not selected:
        # Coba cocokkan berdasarkan tag/nama bila URL memakai variasi kecil
        for p in providers_list:
            if p['tag'].lower().replace(' ', '-') == slug_clean or p['tag'].lower().replace(' ', '') == slug_clean:
                selected = p
                break

    if not selected:
        flash('Provider E-Wallet tidak ditemukan atau belum tersedia.', 'warning')
        return redirect('/kategori/emoney')

    return render_template(
        'user/emoney.html',
        products=selected['products'],
        provider=selected,
        title=f"TOP UP {selected['name'].upper()}",
    )

@user_bp.route('/kategori/<path:nama_kategori>')
def lihat_kategori(nama_kategori):
    kat = nama_kategori.lower().strip()
    
    from app.services.setting_service import is_vip_reseller_enabled
    vip_enabled = is_vip_reseller_enabled()
    
    # 1. Konfigurasi Template & Keyword Pencarian Database
    template_name = 'user/kategori.html'
    keywords = [kat]
    title = nama_kategori.upper()
    
    if kat in ['pascabayar', 'pasca', 'pdam', 'bpjs', 'pbb', 'tagihan', 'ppob']:
        return kategori_pascabayar_view(active_sub=kat)
    
    elif kat == 'pulsa':
        q_pulsa = Product.query.filter(
            Product.category.ilike('%pulsa%')
        )
        if not vip_enabled:
            q_pulsa = q_pulsa.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_pulsa.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        produk_final = []
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            if brand_clean == 'BY.U': brand_clean = 'BYU'
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))
        return render_template('user/pulsa.html', products=produk_final, title='PULSA')

    elif kat == 'data':
        keywords = ['data', 'kuota', 'paket', 'internet', 'inject', 'internetmax']
        filters = [Product.category.ilike(f'%{kw}%') for kw in keywords]
        q_data = Product.query.filter(
            or_(*filters)
        )
        if not vip_enabled:
            q_data = q_data.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_data.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        produk_final = []
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            if brand_clean == 'BY.U': brand_clean = 'BYU'
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))
        return render_template('user/data.html', products=produk_final, title='PAKET DATA')

    elif kat in ['tv', 'tv-berlangganan', 'tv berlangganan']:
        return kategori_tv_index()

    elif kat in ['voucher', 'vouchers', 'voucher-digital', 'voucher-belanja', 'voucher-kuota', 'voucher-fisik']:
        kondisi_voucher = (
            Product.category.ilike('%voucher%') |
            Product.name.ilike('%voucher%') |
            Product.brand.ilike('%voucher%') |
            Product.category.ilike('%aigo%') |
            Product.name.ilike('%aigo%') |
            Product.brand.in_([
                'VIP-ALFAMART VOUCHER', 'VIP-INDOMARET', 'VIP-SPOTIFY', 'VIP-VIDIO', 
                'VIP-CARREFOUR / TRANSMART', 'VIP-YOSHINOYA', 'Tanaka Voucher',
                'VIP-Voucher PSN', 'VIP-Voucher Valorant', 'VIP-Voucher PB Zepetto',
                'VIP-Voucher Razer Gold', 'VIP-Voucher Garena Shell', 'VIP-Voucher Roblox',
                'VIP-Voucher Fortnite V Bucks', 'VIP-Voucher Megaxus'
            ])
        )
        if not vip_enabled:
            kondisi_voucher = kondisi_voucher & ~Product.brand.ilike('VIP-%') & ~Product.name.ilike('%[VIP]%')
        db_products = Product.query.filter(kondisi_voucher).order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        produk_final = []
        brand_set = set()
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            b_clean = (prod.brand or '').replace('VIP-', '').strip()
            if not b_clean:
                b_clean = 'VOUCHER'
            brand_set.add(b_clean)
            produk_final.append(format_product_dict(prod, current_user, provider_tag=b_clean, extra={'brand': b_clean}))

        brands_list = sorted(list(brand_set))
        return render_template(
            'user/kategori.html',
            products=produk_final,
            brands=brands_list,
            title='VOUCHER DIGITAL & KUOTA',
            icon='fas fa-ticket-alt',
            subtitle='Voucher Belanja, Kuota Internet & Hiburan Digital'
        )

    elif kat in ['games', 'voucher game', 'game', 'hiburan', 'voucher-game', 'streaming']:
        from app.models.product import Product as MProduct
        from flask import render_template as m_render, request
        
        # Kondisi dasar: Produk game & voucher
        if vip_enabled:
            kondisi_games = (
                (MProduct.category.ilike('%game%') | MProduct.category.ilike('%voucher%'))
            )
        else:
            kondisi_games = (
                MProduct.category.ilike('%game%') &
                ~MProduct.brand.ilike('VIP-%') &
                ~MProduct.name.ilike('%[VIP]%')
            )
        
        # Ambil daftar unik seluruh game brand untuk selector dropdown
        all_game_brands = [
            b[0].replace('VIP-', '').strip() 
            for b in MProduct.query.with_entities(MProduct.brand).filter(kondisi_games).distinct().order_by(MProduct.brand.asc()).all()
            if b[0]
        ]
        
        # Tangkap filter dari URL (default: ML / Mobile Legends jika ada)
        active_game = request.args.get('game', '').upper().strip()
        active_brand = request.args.get('brand', '').strip()
        search_query = request.args.get('search', '').strip()
        
        # Mapping preset game populer
        preset_map = {
            'ML': {'name': 'Mobile Legends', 'keywords': ['mobile legends'], 'dual': True},
            'FF': {'name': 'Free Fire', 'keywords': ['free fire'], 'dual': False},
            'PUBG': {'name': 'PUBG Mobile', 'keywords': ['pubg'], 'dual': False},
            'VALORANT': {'name': 'Valorant', 'keywords': ['valorant'], 'dual': False},
            'HOK': {'name': 'Honor of Kings', 'keywords': ['honor of kings'], 'dual': False},
            'STEAM': {'name': 'Steam Wallet', 'keywords': ['steam'], 'dual': False},
            'GENSHIN': {'name': 'Genshin / Honkai', 'keywords': ['genshin', 'honkai'], 'dual': True},
            'ROBLOX': {'name': 'Roblox / Garena', 'keywords': ['roblox', 'garena', 'undawn'], 'dual': False},
            'CODM': {'name': 'Call of Duty', 'keywords': ['call of duty', 'codm'], 'dual': False},
            'AOV': {'name': 'Arena of Valor', 'keywords': ['arena of valor', 'aov'], 'dual': False},
            'POINTBLANK': {'name': 'Point Blank', 'keywords': ['point blank', 'pb'], 'dual': False},
            'RAGNAROK': {'name': 'Ragnarok X', 'keywords': ['ragnarok'], 'dual': True},
            'BLOODSTRIKE': {'name': 'Blood Strike', 'keywords': ['blood strike'], 'dual': False},
            'METALSLUG': {'name': 'Metal Slug', 'keywords': ['metal slug'], 'dual': False},
            'UNDAWN': {'name': 'Undawn', 'keywords': ['undawn'], 'dual': False},
        }
        
        if not active_game and not active_brand and not search_query:
            if any('MOBILE LEGENDS' in b.upper() for b in all_game_brands):
                active_game = 'ML'
            elif all_game_brands:
                active_brand = all_game_brands[0]
            else:
                active_game = 'ALL'
            
        base_query = MProduct.query.filter(kondisi_games)
        is_dual_input = False
        
        if active_brand:
            base_query = base_query.filter(MProduct.brand.ilike(f'%{active_brand}%'))
            if 'mobile legends' in active_brand.lower() or 'genshin' in active_brand.lower():
                is_dual_input = True
        elif active_game in preset_map:
            kw_filters = [MProduct.brand.ilike(f'%{kw}%') for kw in preset_map[active_game]['keywords']]
            base_query = base_query.filter(or_(*kw_filters))
            is_dual_input = preset_map[active_game]['dual']
        elif active_game == 'ALL':
            is_dual_input = False
        else:
            active_game = 'ML'
            base_query = base_query.filter(MProduct.brand.ilike('%mobile legends%'))
            is_dual_input = True

        if search_query:
            base_query = base_query.filter(
                MProduct.name.ilike(f'%{search_query}%') | MProduct.brand.ilike(f'%{search_query}%')
            )
            
        db_products = base_query.order_by(MProduct.is_active.desc(), MProduct.sell_price.asc()).all()
        
        produk_final = []
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))
            
        return m_render('user/games.html', 
            products=produk_final,
            all_brands=all_game_brands,
            active_game=active_game,
            active_brand=active_brand,
            is_dual_input=is_dual_input,
            title='VOUCHER & TOP UP GAME',
            search_query=search_query
        )
        
    elif kat in ['emoney', 'e-money', 'e-wallet']:
        providers_list, _, _ = _get_emoney_catalog(vip_enabled)
        return render_template(
            'user/emoney_hub.html',
            providers=providers_list,
            title='Top Up E-Wallet'
        )

    elif kat in ['pln', 'token pln', 'token-pln']:
        kondisi_pln = (
            Product.category.ilike('%pln%') |
            Product.category.ilike('%listrik%') |
            Product.name.ilike('%pln%')
        )
        if not vip_enabled:
            kondisi_pln = kondisi_pln & ~Product.brand.ilike('VIP-%') & ~Product.name.ilike('%[VIP]%')
        db_products = Product.query.filter(
            kondisi_pln
        ).order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        produk_final = []
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            is_pasca = 'PASCA' in (prod.name or '').upper() or 'NONTAGLIS' in (prod.name or '').upper() or 'PASCA' in brand_clean
            kategori_tag = 'PASCABAYAR' if is_pasca else 'PRABAYAR'
            produk_final.append(format_product_dict(prod, current_user, provider_tag=kategori_tag, extra={'brand': brand_clean}))
        from app.services.digiflazz import is_pln_cutoff_time
        return render_template('user/pln.html', products=produk_final, title='TOKEN PLN', is_cutoff=is_pln_cutoff_time())
        
    elif kat in ['telpsms', 'telp-sms', 'telp & sms']:
        keywords = ['telp', 'sms']
        filters = [Product.category.ilike(f'%{kw}%') for kw in keywords]
        q_telp = Product.query.filter(
            or_(*filters)
        )
        if not vip_enabled:
            q_telp = q_telp.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_telp.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        produk_final = []
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))
        return render_template('user/telpsms.html', products=produk_final, title='TELP & SMS')

    elif kat in ['masaaktif', 'masa aktif', 'masa-aktif']:
        kondisi_masaaktif = (
            Product.category.ilike('%masa aktif%') |
            (Product.name.ilike('%masa%') & Product.name.ilike('%aktif%'))
        )
        if not vip_enabled:
            kondisi_masaaktif = kondisi_masaaktif & ~Product.brand.ilike('VIP-%') & ~Product.name.ilike('%[VIP]%')
        db_products = Product.query.filter(kondisi_masaaktif).order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        produk_final = []
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))
        return render_template('user/masaaktif.html', products=produk_final, title='MASA AKTIF')
        
    # 2. Tarik Data Database secara Presisi (Sesuai kolom app/models/product.py Anda)
    filters = [Product.category.ilike(f'%{kw}%') for kw in keywords]
    
    # Perbaikan Filter Mutlak: Jauhkan produk TV dari halaman Games
    base_query = Product.query.filter(or_(*filters))
    if not vip_enabled:
        base_query = base_query.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
    
    if kat in ['games', 'voucher game', 'game', 'hiburan', 'voucher-game']:
        # Tolak semua produk yang kategori atau namanya mengandung unsur TV Berlangganan
        base_query = base_query.filter(
            ~Product.category.ilike('%tv%'),
            ~Product.category.ilike('%streaming%'),
            ~Product.brand.ilike('%vision%'),
            ~Product.brand.ilike('%nex%'),
            ~Product.brand.ilike('%parabola%')
        )
        
    db_products = base_query.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
    
    # 3. Format Data untuk UI (Menerjemahkan Database ke Bahasa UI)
    produk_final = []
    brands_set = set()
    for prod in db_products:
        b_clean = (prod.brand or '').replace('VIP-', '').strip()
        if b_clean:
            brands_set.add(b_clean)
        produk_final.append(format_product_dict(prod, current_user, provider_tag=b_clean, extra={'brand': b_clean}))
        
    # 4. Urutkan: produk aktif terlebih dahulu, lalu berdasarkan harga termurah
    produk_final.sort(key=lambda x: (0 if x.get('is_active') else 1, x.get('harga', 0)))
    brands_list = sorted(list(brands_set))
        
    return render_template(template_name, products=produk_final, brands=brands_list, title=title)


# =====================================================================
# RUTE RIWAYAT (DITAMBAHKAN SECARA AMAN)
# =====================================================================
@user_bp.route('/riwayat')
def riwayat():
    try:
        from app.models.transaction import Transaction
        from flask_login import current_user
        from flask import render_template, request
        from datetime import datetime
        
        if not current_user.is_authenticated:
            return render_template('user/riwayat.html', transactions=[], count_sukses=0, count_antri=0, count_proses=0, count_gagal=0, title='Riwayat (Harap Login)')
            
        from sqlalchemy import or_, and_, not_
        from app.services.balance_notification_service import cleanup_expired_upline_tickets
        cleanup_expired_upline_tickets(max_hours=8)

        upline_pattern = f"%UPLINE_TOPUP:{current_user.id}:%"
        downline_condition = and_(
            Transaction.user_id == current_user.id,
            or_(
                Transaction.sn.is_(None),
                not_(Transaction.sn.like("%UPLINE_TOPUP:%")),
                Transaction.status == 'SUCCESS'
            )
        )
        upline_condition = and_(
            Transaction.sn.like(upline_pattern),
            Transaction.status.in_(['PENDING', 'SUCCESS'])
        )
        query = Transaction.query.filter(or_(downline_condition, upline_condition))
        
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        is_default_range = False
        
        if start_date:
            try:
                sd = datetime.strptime(start_date, '%Y-%m-%d')
                query = query.filter(Transaction.created_at >= sd)
            except: pass
            
        if end_date:
            try:
                ed = datetime.strptime(end_date + ' 23:59:59', '%Y-%m-%d %H:%M:%S')
                query = query.filter(Transaction.created_at <= ed)
            except: pass

        # Default: Jika pengguna tidak memilih filter rentang tanggal, tampilkan 3 hari terakhir saja
        if not start_date and not end_date:
            from datetime import timedelta
            is_default_range = True
            three_days_ago = (datetime.utcnow() - timedelta(days=3)).replace(hour=0, minute=0, second=0, microsecond=0)
            query = query.filter(Transaction.created_at >= three_days_ago)

        # AUTO-SYNC: Cek status terkini transaksi aktif yang masih PROCESSING ke provider (Digiflazz/VIP)
        try:
            from app.routes.transaction import sync_single_transaction
            pending_trxs = Transaction.query.filter(
                Transaction.user_id == current_user.id,
                Transaction.status.in_(['PROCESSING', 'PENDING', 'PROSES']),
                Transaction.payment_status == 'PAID'
            ).order_by(Transaction.created_at.desc()).limit(3).all()

            for pt in pending_trxs:
                sync_single_transaction(pt)
        except Exception as sync_err:
            print(f"[AUTO-SYNC RIWAYAT WARNING]: {sync_err}")

        transactions = query.order_by(Transaction.created_at.desc()).all()
        try:
            from app.services.provider_helper import format_display_sn
            for t in transactions:
                if t.sn and 'UPLINE_TOPUP:' in t.sn:
                    if t.user_id == current_user.id:
                        t.product_name = "Deposit DANA Otomatis (Top-up dari Upline)"
                    else:
                        if not t.product_name or "Topup Upline" in t.product_name:
                            t.product_name = "Top-up Saldo Mitra via DANA"

                if t.sn and getattr(t, 'status', '') in ['FAILED', 'CANCELLED', 'GAGAL']:
                    t.sn = format_display_sn(t.sn, t.status)
        except Exception:
            pass
        
        count_sukses = sum(1 for t in transactions if getattr(t, 'status', '') in ['SUCCESS', 'SUKSES'])
        count_antri = sum(1 for t in transactions if (getattr(t, 'status', '') in ['PENDING', 'UNPAID', 'ANTRI'] and getattr(t, 'payment_status', '') != 'PAID'))
        count_proses = sum(1 for t in transactions if (getattr(t, 'status', '') in ['PROCESSING', 'PROSES'] or (getattr(t, 'payment_status', '') == 'PAID' and getattr(t, 'status', '') in ['PENDING', 'ANTRI', 'PROCESSING', 'PROSES'])))
        count_gagal = sum(1 for t in transactions if getattr(t, 'status', '') in ['FAILED', 'CANCELLED', 'GAGAL'])
        
        return render_template('user/riwayat.html',
                               transactions=transactions,
                               count_sukses=count_sukses,
                               count_antri=count_antri,
                               count_proses=count_proses,
                               count_gagal=count_gagal,
                               is_default_range=is_default_range,
                               title='Riwayat Transaksi')
    except Exception as e:
        import traceback
        return f"<h3>🚨 ERROR RIWAYAT:</h3><p>{str(e)}</p><pre>{traceback.format_exc()}</pre>", 500




# =====================================================================
# RUTE PROFIL & LOGIN WHATSAPP (SIAP UNTUK BOT OTP)
# =====================================================================
@user_bp.route('/profil', methods=['GET', 'POST'])
@csrf.exempt
def profil():
    from app.models.user import User
    from app.extensions import db
    from flask_login import login_user, logout_user, current_user
    from flask import render_template, request, redirect, url_for, flash
    from werkzeug.security import generate_password_hash, check_password_hash
    
    if request.method == 'POST':
        action = request.form.get('action')
        
        # LOGIKA LOGOUT
        if action == 'logout':
            if current_user and current_user.is_authenticated:
                from app.services.session_service import log_session_event
                old_dev = getattr(current_user, 'active_device_name', '-')
                old_ip = getattr(current_user, 'active_device_ip', '-')
                log_session_event(current_user.id, current_user.phone, 'LOGOUT', old_dev, old_ip, 'Logout manual oleh pengguna')
                current_user.current_session_token = None
                current_user.last_active_at = None
                current_user.active_device_uuid = None
                db.session.commit()
            session.pop('session_token', None)
            logout_user()
            flash('Anda telah berhasil keluar.', 'success')
            return redirect(url_for('user.dashboard'))
            
        # LOGIKA LOGIN (Via Password)
        elif action == 'login':
            identifier = request.form.get('username') # Bisa diisi Username atau No WA
            password = request.form.get('password')
            
            # Cari berdasarkan username
            user = User.query.filter_by(name=identifier).first()
            
            # Jika tidak ketemu, cari berdasarkan nama atau nomor WA
            if not user:
                if hasattr(User, 'name'):
                    user = User.query.filter_by(name=identifier).first()
                if not user and hasattr(User, 'phone'):
                    user = User.query.filter_by(phone=identifier).first()
                    
            if user:
                # Validasi Password (Mendukung hash atau plain text sementara)
                password_match = False
                try:
                    if hasattr(user, 'check_password'):
                        password_match = user.check_password(password)
                    elif hasattr(user, 'password_hash'):
                        password_match = check_password_hash(user.password_hash, password)
                    elif hasattr(user, 'password'):
                        # Jika password belum di hash di database lama
                        password_match = check_password_hash(user.password, password) if user.password.startswith('pbkdf2') else (user.password == password)
                except:
                    # Fallback darurat
                    password_match = (getattr(user, 'password', '') == password)

                if password_match:
                    login_user(user, remember=True)
                    flash('Berhasil masuk! Selamat datang kembali.', 'success')
                    return redirect(url_for('user.profil'))
                else:
                    flash('Gagal! Password yang Anda masukkan salah.', 'danger')
            else:
                flash('Gagal! Akun tidak ditemukan di sistem.', 'danger')
                
        # =====================================================================
        # 1. CEK STATUS BOT WHATSAPP
        # =====================================================================
        elif action == 'check_wa_status':
            from flask import jsonify
            from app.wa_helper import is_wa_bot_connected
            connected = is_wa_bot_connected()
            return jsonify({'status': 'success', 'connected': connected})

        # =====================================================================
        # 2. LOGIKA PENDAFTARAN (REGISTER DENGAN OTP)
        # =====================================================================
        elif action == 'request_otp_baru':
            from flask import jsonify
            from app.models.user import User
            from app.wa_helper import is_wa_bot_connected, kirim_wa_otp
            from app.services.otp_service import create_otp, get_phone_variants
            
            new_username = (request.form.get('new_username') or request.json.get('new_username') if request.is_json else request.form.get('new_username') or '').strip()
            new_whatsapp = (request.form.get('new_whatsapp') or request.json.get('new_whatsapp') if request.is_json else request.form.get('new_whatsapp') or '').strip()
            new_password = (request.form.get('new_password') or request.json.get('new_password') if request.is_json else request.form.get('new_password') or '').strip()
            
            if not new_username or not new_whatsapp or not new_password:
                return jsonify({'status': 'error', 'message': 'Semua field wajib diisi.'})

            # Cek apakah username / WA sudah dipakai
            clean_wa = ''.join(filter(str.isdigit, str(new_whatsapp)))
            variants = get_phone_variants(clean_wa)
            cek_user = User.query.filter((User.name == new_username) | (User.phone.in_(variants))).first()
            if cek_user:
                return jsonify({'status': 'error', 'message': 'Username atau No. WhatsApp sudah terdaftar.'})
            
            # Cek status bot WhatsApp
            bot_online = is_wa_bot_connected()
            p_hash = generate_password_hash(new_password)
            
            if bot_online:
                # Simpan OTP ke tabel database OtpCode (dengan password ter-hash)
                otp_kode = create_otp(new_whatsapp, action='register', username=new_username, password_hash=p_hash)
                terkirim = kirim_wa_otp(new_whatsapp, otp_kode, action='register')
                if terkirim:
                    return jsonify({
                        'status': 'success',
                        'bot_online': True,
                        'message': 'Kode OTP pendaftaran telah dikirim ke WhatsApp Anda!'
                    })
                else:
                    bot_online = False

            # Jika bot offline atau pengiriman gagal -> arahkan ke OTP Manual
            return jsonify({
                'status': 'bot_offline',
                'bot_online': False,
                'allow_manual': True,
                'phone': clean_wa,
                'name': new_username,
                'message': 'Layanan Bot WhatsApp otomatis sedang offline / tidak terhubung. Anda dapat menggunakan Bantuan OTP Manual ke Admin/CS.'
            })

        elif action == 'verify_otp_baru':
            from flask import jsonify
            from app.models.user import User
            from flask_login import login_user
            from app.services.otp_service import verify_otp, get_phone_variants
            from app.models.otp import OtpCode
            from werkzeug.security import generate_password_hash
            
            new_whatsapp = (request.form.get('new_whatsapp') or (request.json.get('new_whatsapp') if request.is_json else None) or '').strip()
            otp_input = (request.form.get('otp') or (request.json.get('otp') if request.is_json else None) or '').strip()
            
            if not new_whatsapp or not otp_input:
                return jsonify({'status': 'error', 'message': 'Nomor WhatsApp dan kode OTP wajib diisi.'})
                
            is_valid, msg, user_data = verify_otp(new_whatsapp, otp_input, action='register')
            if not is_valid:
                return jsonify({'status': 'error', 'message': msg})
                
            # Normalisasi nomor WhatsApp (bersihkan karakter non-digit)
            clean_wa = ''.join(filter(str.isdigit, str(new_whatsapp)))
            if clean_wa.startswith('628'):
                norm_wa = '0' + clean_wa[2:]
            else:
                norm_wa = clean_wa

            # Cek apakah nomor sudah terdaftar sebelumnya
            variants = get_phone_variants(clean_wa)
            existing_user = User.query.filter(User.phone.in_(variants)).first()
            if existing_user:
                login_user(existing_user, remember=True)
                from app.services.session_service import adopt_session_gracefully
                adopt_session_gracefully(existing_user, request, session)
                from app.services.setting_service import get_store_name
                return jsonify({'status': 'success', 'message': f'Akun Anda sudah terdaftar. Selamat datang di {get_store_name()}!'})

            # Ambil password hash terverifikasi dari data OTP
            password_hash_final = user_data.get('password_hash')
            if not password_hash_final:
                last_otp = OtpCode.query.filter(OtpCode.phone.in_(variants)).order_by(OtpCode.id.desc()).first()
                if last_otp and last_otp.password_hash:
                    password_hash_final = last_otp.password_hash
                else:
                    password_hash_final = generate_password_hash('GarudaTel123!')

            uname = user_data.get('username') or norm_wa

            # Cek kode referral upline jika ada
            ref_code = (request.form.get('referral_code') or (request.json.get('referral_code') if request.is_json else None) or session.get('upline_ref') or '').strip()
            upline_id = None
            if ref_code:
                clean_ref = str(ref_code).strip()
                upline_user = User.query.filter((User.referral_code == clean_ref) | (User.phone == clean_ref)).first()
                if upline_user and upline_user.is_vip_active():
                    upline_id = upline_user.id
                    session.pop('upline_ref', None)

            try:
                new_user = User(
                    name=uname,
                    phone=norm_wa,
                    password_hash=password_hash_final,
                    role='user',
                    upline_id=upline_id,
                    balance=0.0,
                    is_active=True
                )
                db.session.add(new_user)
                db.session.commit()
                ensure_user_referral_code(new_user)
                
                login_user(new_user, remember=True)
                from app.services.session_service import adopt_session_gracefully
                adopt_session_gracefully(new_user, request, session)

                from app.services.setting_service import get_store_name
                return jsonify({'status': 'success', 'message': f'Pendaftaran berhasil! Selamat datang di {get_store_name()}.'})
            except Exception as e_save:
                db.session.rollback()
                return jsonify({'status': 'error', 'message': f'Gagal mendaftarkan akun: {str(e_save)}'})

        # =====================================================================
        # 3. LOGIKA MASUK (LOGIN 2-STEP DENGAN OTP)
        # =====================================================================
        elif action == 'login_step1':
            from flask import jsonify
            from app.models.user import User
            from app.wa_helper import is_wa_bot_connected, kirim_wa_otp_login
            from app.services.otp_service import create_otp, get_phone_variants

            identifier = (request.form.get('username') or request.json.get('username') if request.is_json else request.form.get('username') or '').strip()
            password = (request.form.get('password') or request.json.get('password') if request.is_json else request.form.get('password') or '').strip()
            req_device_uuid = (request.form.get('device_uuid') or request.json.get('device_uuid') if request.is_json else request.form.get('device_uuid') or '').strip()

            if not identifier or not password:
                return jsonify({'status': 'error', 'message': 'Username dan Kata Sandi wajib diisi.'})

            # Cari pengguna berdasarkan nama atau variasi nomor telepon
            clean_id = ''.join(filter(str.isdigit, str(identifier)))
            variants = get_phone_variants(clean_id) if clean_id else []
            user = User.query.filter(
                (User.name == identifier) | (User.phone.in_(variants)) if variants else (User.name == identifier)
            ).first()

            if not user or not user.check_password(password):
                return jsonify({'status': 'error', 'message': 'Username / No. WhatsApp atau Kata Sandi salah!'})

            if not user.is_active:
                return jsonify({'status': 'error', 'message': 'Akun Anda dinonaktifkan. Silakan hubungi Admin.'})

            # =====================================================================
            # PENCEGATAN 1 AKUN 1 LOGIN AKTIF (SEBELUM MENGIRIMKAN KODE OTP)
            # =====================================================================
            if user.is_session_active():
                is_same_device = bool(user.active_device_uuid and req_device_uuid and user.active_device_uuid == req_device_uuid)
                if not is_same_device:
                    # JANGAN KIRIM KODE OTP DULU! Berikan peringatan konflik perangkat
                    return jsonify({
                        'status': 'device_conflict',
                        'message': f'Akun ini masih aktif login di perangkat lain ({user.active_device_name or "Perangkat Lain"}).',
                        'active_device': user.active_device_name or 'Perangkat Lain',
                        'last_active': user.last_active_at_wib,
                        'has_pin': bool(user.pin_hash),
                        'phone': user.phone
                    })

            # Kredensial cocok & tidak ada konflik sesi! Kirim OTP via bot WhatsApp
            bot_online = is_wa_bot_connected()
            if bot_online:
                otp_code = create_otp(user.phone, action='login', username=user.name)
                terkirim = kirim_wa_otp_login(user.phone, otp_code)
                if terkirim:
                    p_str = str(user.phone)
                    masked = p_str[:4] + "****" + p_str[-3:] if len(p_str) > 7 else p_str
                    return jsonify({
                        'status': 'otp_sent',
                        'bot_online': True,
                        'phone': user.phone,
                        'masked_phone': masked,
                        'message': f'Kredensial cocok! Kode OTP keamanan telah dikirim ke WhatsApp Anda ({masked}).'
                    })
                else:
                    bot_online = False

            return jsonify({
                'status': 'bot_offline',
                'bot_online': False,
                'allow_manual': True,
                'phone': user.phone,
                'name': user.name,
                'message': 'Kredensial Anda benar, namun Bot WhatsApp sedang tidak terhubung. Silakan gunakan Bantuan OTP Manual untuk masuk.'
            })

        elif action == 'login_step2':
            from flask import jsonify
            import secrets
            from app.models.user import User
            from app.services.otp_service import verify_otp, get_phone_variants
            from app.services.session_service import parse_device_info, get_client_ip, log_session_event
            from flask_login import login_user

            phone = request.form.get('phone') or (request.json.get('phone') if request.is_json else None)
            otp_input = request.form.get('otp') or (request.json.get('otp') if request.is_json else None)
            req_device_uuid = (request.form.get('device_uuid') or request.json.get('device_uuid') if request.is_json else request.form.get('device_uuid') or '').strip()

            if not phone or not otp_input:
                return jsonify({'status': 'error', 'message': 'Nomor WhatsApp dan kode OTP wajib diisi.'})

            is_valid, msg, _ = verify_otp(phone, otp_input, action='login')
            if not is_valid:
                return jsonify({'status': 'error', 'message': msg})

            clean_p = ''.join(filter(str.isdigit, str(phone)))
            variants = get_phone_variants(clean_p)
            user = User.query.filter(User.phone.in_(variants)).first()
            if not user:
                return jsonify({'status': 'error', 'message': 'Akun pengguna tidak ditemukan.'})

            # Terbitkan Kunci Token Sesi Baru
            new_token = secrets.token_hex(32)
            dev_name = parse_device_info(request.headers.get('User-Agent'))
            client_ip = get_client_ip(request)

            user.current_session_token = new_token
            user.last_active_at = datetime.utcnow()
            user.active_device_name = dev_name
            user.active_device_ip = client_ip
            user.active_device_uuid = req_device_uuid or secrets.token_hex(16)
            db.session.commit()

            session['session_token'] = new_token
            session['device_uuid'] = user.active_device_uuid

            log_session_event(
                user_id=user.id,
                phone=user.phone,
                event_type='LOGIN',
                device_name=dev_name,
                ip_address=client_ip,
                details='Login berhasil dengan verifikasi OTP'
            )

            login_user(user, remember=True)
            return jsonify({'status': 'success', 'message': 'Login berhasil! Mengalihkan...'})

        # =====================================================================
        # 3B. LOGIKA MINTA OTP PEMINDAHAN PERANGKAT DARURAT (GANTI HP MANDIRI)
        # =====================================================================
        elif action == 'request_otp_emergency_switch':
            from flask import jsonify
            from app.models.user import User
            from app.services.otp_service import get_phone_variants
            from app.services.session_service import send_emergency_switch_otp

            identifier = (request.form.get('username') or request.json.get('username') if request.is_json else request.form.get('username') or '').strip()
            password = (request.form.get('password') or request.json.get('password') if request.is_json else request.form.get('password') or '').strip()

            if not identifier or not password:
                return jsonify({'status': 'error', 'message': 'Username dan Kata Sandi wajib diisi.'})

            clean_id = ''.join(filter(str.isdigit, str(identifier)))
            variants = get_phone_variants(clean_id) if clean_id else []
            user = User.query.filter(
                (User.name == identifier) | (User.phone.in_(variants)) if variants else (User.name == identifier)
            ).first()

            if not user or not user.check_password(password):
                return jsonify({'status': 'error', 'message': 'Kredensial akun tidak valid.'})

            if not user.is_active:
                return jsonify({'status': 'error', 'message': 'Akun dinonaktifkan. Silakan hubungi Admin.'})

            terkirim, otp_code = send_emergency_switch_otp(user, request)
            if terkirim:
                p_str = str(user.phone)
                masked = p_str[:4] + "****" + p_str[-3:] if len(p_str) > 7 else p_str
                return jsonify({
                    'status': 'otp_sent',
                    'phone': user.phone,
                    'masked_phone': masked,
                    'has_pin': bool(user.pin_hash),
                    'message': f'Kode OTP darurat pemindahan akun telah dikirim ke WhatsApp Anda ({masked}).'
                })
            else:
                return jsonify({
                    'status': 'error',
                    'message': 'Gagal mengirim OTP darurat via WhatsApp. Pastikan bot aktif atau hubungi Admin.'
                })

        # =====================================================================
        # 3C. LOGIKA EKSEKUSI PEMINDAHAN MANDIRI DARURAT KE HP BARU
        # =====================================================================
        elif action == 'emergency_switch_device':
            from flask import jsonify
            import secrets
            from werkzeug.security import check_password_hash
            from app.models.user import User
            from app.services.otp_service import verify_otp, get_phone_variants
            from app.services.session_service import parse_device_info, get_client_ip, log_session_event, send_switch_success_notification
            from flask_login import login_user

            phone = request.form.get('phone') or (request.json.get('phone') if request.is_json else None)
            password = request.form.get('password') or (request.json.get('password') if request.is_json else None)
            otp_input = request.form.get('otp') or (request.json.get('otp') if request.is_json else None)
            pin_input = request.form.get('pin') or (request.json.get('pin') if request.is_json else None)
            req_device_uuid = (request.form.get('device_uuid') or request.json.get('device_uuid') if request.is_json else request.form.get('device_uuid') or '').strip()

            if not phone or not otp_input:
                return jsonify({'status': 'error', 'message': 'Nomor WhatsApp dan kode OTP wajib diisi.'})

            clean_p = ''.join(filter(str.isdigit, str(phone)))
            variants = get_phone_variants(clean_p)
            user = User.query.filter(User.phone.in_(variants)).first()
            if not user:
                return jsonify({'status': 'error', 'message': 'Akun pengguna tidak ditemukan.'})

            # 1. Validasi Password
            if password and not user.check_password(password):
                return jsonify({'status': 'error', 'message': 'Kata Sandi salah!'})

            # 2. Validasi PIN Adaptif (Jika akun memiliki PIN Transaksi)
            if user.pin_hash:
                if not pin_input:
                    return jsonify({'status': 'error', 'message': 'PIN Transaksi 6-digit wajib diisi!'})
                if not check_password_hash(user.pin_hash, str(pin_input).strip()):
                    return jsonify({'status': 'error', 'message': 'PIN Transaksi yang Anda masukkan salah!'})

            # 3. Validasi Kode OTP Darurat
            is_valid, msg, _ = verify_otp(phone, otp_input, action='emergency_switch')
            if not is_valid:
                return jsonify({'status': 'error', 'message': msg})

            # 4. EKSEKUSI PEMINDAHAN PERANGKAT & HANGUSKAN SESI LAMA
            old_device = user.active_device_name or "Perangkat Sebelumnya"
            old_ip = user.active_device_ip or "-"
            new_device = parse_device_info(request.headers.get('User-Agent'))
            new_ip = get_client_ip(request)
            new_token = secrets.token_hex(32)

            user.current_session_token = new_token
            user.last_active_at = datetime.utcnow()
            user.active_device_name = new_device
            user.active_device_ip = new_ip
            user.active_device_uuid = req_device_uuid or secrets.token_hex(16)
            db.session.commit()

            session['session_token'] = new_token
            session['device_uuid'] = user.active_device_uuid

            # Catat ke Log Audit Admin
            log_session_event(
                user_id=user.id,
                phone=user.phone,
                event_type='EMERGENCY_SWITCH',
                device_name=new_device,
                ip_address=new_ip,
                details=f"Pemindahan mandiri darurat dari {old_device} ({old_ip}) ke {new_device} ({new_ip})"
            )

            # Kirim notifikasi keamanan WhatsApp ke nomor toko
            send_switch_success_notification(user, new_device, new_ip)

            login_user(user, remember=True)
            return jsonify({
                'status': 'success',
                'message': 'Akun berhasil dipindahkan ke perangkat ini! Sesi di perangkat sebelumnya telah di-logout otomatis.'
            })

        # =====================================================================
        # 4. LOGIKA LUPA PASSWORD (BERBASIS OTP)
        # =====================================================================
        elif action == 'forgot_password_step1':
            from flask import jsonify
            from app.models.user import User
            from app.wa_helper import is_wa_bot_connected, kirim_wa_otp_reset
            from app.services.otp_service import create_otp, get_phone_variants

            username = (request.form.get('username') or request.json.get('username') if request.is_json else request.form.get('username') or '').strip()
            phone = (request.form.get('phone') or request.json.get('phone') if request.is_json else request.form.get('phone') or '').strip()

            if not username or not phone:
                return jsonify({'status': 'error', 'message': 'Username dan Nomor WhatsApp terdaftar wajib diisi!'})

            clean_p = ''.join(filter(str.isdigit, str(phone)))
            variants = get_phone_variants(clean_p)
            user = User.query.filter(
                (User.name == username),
                User.phone.in_(variants)
            ).first()

            if not user:
                return jsonify({
                    'status': 'error',
                    'message': 'Username dan Nomor WhatsApp tidak cocok atau tidak terdaftar di sistem kami.'
                })

            bot_online = is_wa_bot_connected()
            if bot_online:
                otp_code = create_otp(user.phone, action='reset_password', username=user.name)
                terkirim = kirim_wa_otp_reset(user.phone, otp_code)
                if terkirim:
                    return jsonify({
                        'status': 'otp_sent',
                        'bot_online': True,
                        'phone': user.phone,
                        'message': 'Kode OTP pemulihan kata sandi telah dikirim ke WhatsApp Anda!'
                    })
                else:
                    bot_online = False

            return jsonify({
                'status': 'bot_offline',
                'bot_online': False,
                'allow_manual': True,
                'phone': user.phone,
                'name': user.name,
                'message': 'Identitas cocok, namun Bot WhatsApp sedang offline. Silakan gunakan Bantuan OTP Manual untuk ganti kata sandi.'
            })

        elif action == 'forgot_password_step2':
            from flask import jsonify
            from app.services.otp_service import verify_otp, get_phone_variants
            import secrets
            import time

            phone = request.form.get('phone') or (request.json.get('phone') if request.is_json else None)
            otp_input = request.form.get('otp') or (request.json.get('otp') if request.is_json else None)

            if not phone or not otp_input:
                return jsonify({'status': 'error', 'message': 'Nomor WhatsApp dan kode OTP wajib diisi.'})

            is_valid, msg, _ = verify_otp(phone, otp_input, action='reset_password')
            if not is_valid:
                return jsonify({'status': 'error', 'message': msg})

            # Terbitkan token kriptografis berbatas waktu (5 menit)
            reset_token = secrets.token_urlsafe(32)
            clean_p = ''.join(filter(str.isdigit, str(phone)))
            session['reset_pwd_token'] = reset_token
            session['reset_pwd_phone'] = clean_p
            session['reset_pwd_expires'] = time.time() + 300  # 5 menit

            return jsonify({
                'status': 'success',
                'reset_token': reset_token,
                'message': 'Kode OTP cocok! Silakan buat kata sandi baru Anda.'
            })

        elif action == 'forgot_password_step3':
            from flask import jsonify
            from app.models.user import User
            from app.services.otp_service import get_phone_variants
            from flask_login import login_user
            import time
            import secrets

            phone = (request.form.get('phone') or request.json.get('phone') if request.is_json else request.form.get('phone') or '').strip()
            new_password = (request.form.get('new_password') or request.json.get('new_password') if request.is_json else request.form.get('new_password') or '').strip()
            reset_token = (request.form.get('reset_token') or request.json.get('reset_token') if request.is_json else request.form.get('reset_token') or '').strip()

            if not phone or not new_password:
                return jsonify({'status': 'error', 'message': 'Data tidak lengkap.'})

            # Validasi Token Keamanan Reset Password (Cegah Account Takeover SEC-VULN-01)
            sess_token = session.get('reset_pwd_token')
            sess_phone = session.get('reset_pwd_phone')
            sess_exp = session.get('reset_pwd_expires', 0)

            clean_p = ''.join(filter(str.isdigit, str(phone)))
            variants = get_phone_variants(clean_p)

            # Validasi apakah token cocok dengan sesi atau token parameter, nomor HP cocok, dan belum kedaluwarsa
            token_to_verify = reset_token or sess_token
            if not token_to_verify or not sess_token or not secrets.compare_digest(token_to_verify, sess_token):
                return jsonify({'status': 'error', 'message': 'Sesi verifikasi OTP tidak valid atau kedaluwarsa. Silakan ulangi langkah verifikasi OTP.'}), 403

            if time.time() > sess_exp:
                session.pop('reset_pwd_token', None)
                session.pop('reset_pwd_phone', None)
                session.pop('reset_pwd_expires', None)
                return jsonify({'status': 'error', 'message': 'Sesi verifikasi telah kedaluwarsa (lebih dari 5 menit). Silakan minta kode OTP baru.'}), 403

            if sess_phone not in variants and clean_p != sess_phone:
                return jsonify({'status': 'error', 'message': 'Nomor WhatsApp tidak cocok dengan sesi verifikasi OTP.'}), 403

            if len(new_password) < 6:
                return jsonify({'status': 'error', 'message': 'Kata sandi minimal 6 karakter.'})

            user = User.query.filter(User.phone.in_(variants)).first()
            if not user:
                return jsonify({'status': 'error', 'message': 'Pengguna tidak ditemukan.'})

            user.set_password(new_password)
            db.session.commit()

            # Bersihkan sesi token setelah berhasil dipakai (One-Time Use)
            session.pop('reset_pwd_token', None)
            session.pop('reset_pwd_phone', None)
            session.pop('reset_pwd_expires', None)

            login_user(user, remember=True)
            return jsonify({
                'status': 'success',
                'message': 'Kata sandi berhasil diperbarui! Selamat datang kembali.'
            })

        # =====================================================================
        # 5. LOGIKA BANTUAN OTP MANUAL (APPROVAL TELEGRAM CS & PANEL ADMIN)
        # =====================================================================
        elif action == 'request_manual_otp':
            from flask import jsonify
            from app.models.otp_manual import OtpManualRequest
            from app.services.telegram_service import send_emergency_otp_request
            from app.services.otp_service import get_phone_variants
            import json

            phone = request.form.get('phone') or (request.json.get('phone') if request.is_json else None)
            name = request.form.get('name') or (request.json.get('name') if request.is_json else None)
            action_type = request.form.get('action_type') or request.form.get('purpose') or (request.json.get('action_type') if request.is_json else 'register')
            temp_data_raw = request.form.get('temp_data') or (request.json.get('temp_data') if request.is_json else None)

            if not phone:
                return jsonify({'status': 'error', 'message': 'Nomor WhatsApp wajib diisi.'})

            clean_num = ''.join(filter(str.isdigit, str(phone)))
            variants = get_phone_variants(clean_num)

            # 1. Cek apakah nomor ini pernah DITOLAK (REJECTED) dan belum dibuka blokirnya
            latest_rejection = OtpManualRequest.query.filter(
                OtpManualRequest.phone.in_(variants),
                OtpManualRequest.status == 'REJECTED'
            ).order_by(OtpManualRequest.id.desc()).first()

            if latest_rejection:
                reason = latest_rejection.rejection_reason or 'Permintaan ditolak oleh Administrator'
                return jsonify({
                    'status': 'rejected',
                    'rejection_reason': reason,
                    'message': f"Permintaan OTP manual untuk nomor ini sebelumnya telah DITOLAK oleh Admin/CS.\nAlasan: \"{reason}\".\nSilakan hubungi CS jika Anda merasa ini adalah kekeliruan."
                })

            # 2. Cek apakah sudah ada request PENDING yang masih berjalan
            pending_req = OtpManualRequest.query.filter(
                OtpManualRequest.phone.in_(variants),
                OtpManualRequest.status == 'PENDING'
            ).order_by(OtpManualRequest.id.desc()).first()

            if pending_req:
                return jsonify({
                    'status': 'pending_approval',
                    'request_id': pending_req.id,
                    'message': 'Permintaan bantuan Anda sebelumnya sedang menunggu persetujuan Admin/CS. Mohon menunggu sebentar...'
                })

            # 3. Buat request baru berstatus PENDING
            temp_str = json.dumps(temp_data_raw) if isinstance(temp_data_raw, dict) else (temp_data_raw or None)
            new_req = OtpManualRequest(
                phone=clean_num,
                name=name,
                action=action_type,
                temp_data=temp_str,
                status='PENDING',
                ip_address=request.remote_addr
            )
            db.session.add(new_req)
            db.session.commit()

            # 4. Kirim notifikasi seketika ke Bot CS Telegram
            tele_ok, tele_msg, _ = send_emergency_otp_request(
                phone=clean_num,
                otp_code=None,
                user_name=name,
                action_type=action_type,
                request_id=new_req.id,
                status='PENDING'
            )

            return jsonify({
                'status': 'pending_approval',
                'request_id': new_req.id,
                'message': 'Permintaan bantuan OTP Manual telah diteruskan ke Admin & CS Telegram kami. Mohon menunggu persetujuan Admin...'
            })

        elif action == 'check_manual_otp_status':
            from flask import jsonify
            from app.models.otp_manual import OtpManualRequest
            from app.services.otp_service import get_phone_variants

            req_id = request.form.get('request_id') or (request.json.get('request_id') if request.is_json else None)
            phone = request.form.get('phone') or (request.json.get('phone') if request.is_json else None)

            manual_req = None
            if req_id:
                manual_req = OtpManualRequest.query.get(req_id)
            elif phone:
                clean_num = ''.join(filter(str.isdigit, str(phone)))
                variants = get_phone_variants(clean_num)
                manual_req = OtpManualRequest.query.filter(OtpManualRequest.phone.in_(variants)).order_by(OtpManualRequest.id.desc()).first()

            if not manual_req:
                return jsonify({'status': 'not_found', 'message': 'Permintaan tidak ditemukan.'})

            return jsonify({
                'status': manual_req.status,
                'rejection_reason': manual_req.rejection_reason,
                'is_expired': manual_req.is_expired(),
                'message': f'Status permintaan: {manual_req.status}'
            })
            
    ref = request.args.get('ref', '').strip()
    if ref:
        session['upline_ref'] = ref
    return render_template('user/profil.html', title='Profil Akun')


# --- INJEKSI ROUTE KHUSUS KEAMANAN ---
@user_bp.route('/update_security', methods=['POST'])
@csrf.exempt
@login_required
def update_security():
    from werkzeug.security import check_password_hash, generate_password_hash
    from flask import request, flash, redirect, url_for
    from app.extensions import db
    from app.models.user import User

    action = request.form.get('action')
    user_db = User.query.get(current_user.id)

    if not user_db:
        flash('Sesi tidak valid!', 'error')
        return redirect('/profil')

    if action == 'change_password':
        old_pass = request.form.get('old_password')
        new_pass = request.form.get('new_password')
        if not check_password_hash(user_db.password_hash, old_pass):
            flash('Password lama salah!', 'error')
            return redirect('/profil')
        if len(new_pass) < 6:
            flash('Password baru minimal 6 karakter!', 'error')
            return redirect('/profil')
        user_db.set_password(new_pass)
        db.session.commit()
        flash('Password berhasil diperbarui!', 'success')

    elif action == 'change_pin':
        old_pin = request.form.get('old_pin')
        new_pin = request.form.get('new_pin')
        if user_db.pin_hash:
            if not check_password_hash(user_db.pin_hash, old_pin):
                flash('PIN lama salah!', 'error')
                return redirect('/profil')
        if not new_pin or len(new_pin) != 6 or not new_pin.isdigit():
            flash('PIN baru harus 6 digit angka!', 'error')
            return redirect('/profil')
        user_db.pin_hash = generate_password_hash(new_pin)
        db.session.commit()
        flash('PIN Transaksi berhasil diatur!', 'success')

    return redirect('/profil')
# -------------------------------------


# =====================================================================
# RUTE SISTEM MULTI-TIER, LANGGANAN & MANAJEMEN DOWNLINE VIP
# =====================================================================
@user_bp.route('/account/upgrade', methods=['GET', 'POST'])
@user_bp.route('/upgrade', methods=['GET', 'POST'])
def account_upgrade():
    """Halaman pemilihan dan proses upgrade paket langganan Reseller dan VIP."""
    if not current_user.is_authenticated:
        flash('Silakan masuk terlebih dahulu untuk mengakses upgrade langganan.', 'warning')
        return redirect('/profil')

    tier_cfg = get_tier_settings()

    if request.method == 'POST':
        target_role = request.form.get('target_role') or (request.json.get('target_role') if request.is_json else '')
        target_role = str(target_role).lower().strip()
        ok, msg, updated_user = process_subscription_upgrade(current_user, target_role)
        if request.is_json:
            return jsonify({
                'status': 'success' if ok else 'error',
                'message': msg,
                'role': updated_user.role if updated_user else current_user.role,
                'balance': updated_user.balance if updated_user else current_user.balance,
                'expires_at': updated_user.role_expires_at.strftime('%d/%m/%Y %H:%M') if (updated_user and updated_user.role_expires_at) else None
            }), (200 if ok else 400)
        
        flash(msg, 'success' if ok else 'danger')
        return redirect(url_for('user.account_upgrade'))

    effective_role = current_user.get_effective_role()
    remaining_days = current_user.get_remaining_days()
    return render_template(
        'user/upgrade.html',
        title='UPGRADE TINGKATAN AKUN',
        tier_cfg=tier_cfg,
        effective_role=effective_role,
        remaining_days=remaining_days
    )

@user_bp.route('/vip/downline')
def vip_downline():
    """Pengalihan fitur downline ke sistem Kunci Kasir & Multi-Cabang VIP (Model SaaS)."""
    if not current_user.is_authenticated:
        flash('Silakan masuk terlebih dahulu untuk mengakses fitur VIP.', 'warning')
        return redirect('/profil')

    if not current_user.is_vip_active():
        flash('Fitur Kunci Kasir & Multi-Cabang eksklusif untuk akun VIP. Silakan aktifkan VIP Bisnis untuk toko Anda.', 'info')
        return redirect(url_for('user.account_upgrade'))

    return redirect('/vip/devices')

@user_bp.route('/vip/downline/claim', methods=['POST'])
def vip_claim_commission():
    """Pencairan saldo komisi downline ke Saldo Utama (Khusus Tanggal 28 WIB)."""
    if not current_user.is_authenticated:
        return jsonify({'status': 'error', 'message': 'Silakan masuk terlebih dahulu.'}), 401

    ok, msg, amount = claim_monthly_commission(current_user)
    return jsonify({
        'status': 'success' if ok else 'error',
        'message': msg,
        'amount': amount,
        'balance': current_user.balance,
        'commission_balance': current_user.commission_balance
    }), (200 if ok else 400)


@user_bp.route('/informasi')
@user_bp.route('/mutasi')
@user_bp.route('/mutations')
@login_required
def informasi():
    try:
        from app.services.mutasi_service import get_user_mutations, get_user_available_mutation_months
        # Tampilkan mutasi 30 hari terakhir secara default
        res = get_user_mutations(current_user.id, days=30)
        mutasi_data = res.get('mutations', [])
        stats = res.get('stats', {
            'current_balance': float(getattr(current_user, 'balance', 0.0) or 0.0),
            'starting_balance': float(getattr(current_user, 'balance', 0.0) or 0.0),
            'ending_balance': float(getattr(current_user, 'balance', 0.0) or 0.0),
            'total_pemasukan': 0.0,
            'total_pengeluaran': 0.0,
            'total_refund': 0.0,
            'count': 0
        })
        available_months = get_user_available_mutation_months(current_user.id)
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[MUTASI SERVICE ERROR]: {e}")
        mutasi_data = []
        stats = {
            'current_balance': float(getattr(current_user, 'balance', 0.0) or 0.0),
            'starting_balance': 0.0,
            'ending_balance': 0.0,
            'total_pemasukan': 0.0,
            'total_pengeluaran': 0.0,
            'total_refund': 0.0,
            'count': 0
        }
        available_months = []
        
    try:
        return render_template('user/informasi.html', mutasi_data=mutasi_data, stats=stats, available_months=available_months)
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[MUTASI RENDER ERROR]: {e}")
        # Fallback aman
        return render_template('user/informasi.html', mutasi_data=[], stats=stats, available_months=available_months)


@user_bp.route('/mutasi/download-pdf')
@user_bp.route('/mutasi/rekening-koran')
@login_required
def download_mutasi_pdf():
    """Mengunduh Rekening Koran Bulanan Pengguna dalam format PDF resmi perbankan."""
    from datetime import datetime, timedelta
    from flask import send_file, flash, redirect, url_for
    import traceback

    try:
        from app.services.mutasi_service import get_user_mutations
        from app.services.pdf_statement_service import generate_monthly_statement_pdf

        now_wib = datetime.utcnow() + timedelta(hours=7)
        try:
            req_month = request.args.get('month', default=now_wib.month, type=int)
            req_year = request.args.get('year', default=now_wib.year, type=int)
        except Exception:
            req_month = now_wib.month
            req_year = now_wib.year

        if not req_month or req_month < 1 or req_month > 12:
            req_month = now_wib.month
        if not req_year or req_year < 2020 or req_year > 2035:
            req_year = now_wib.year

        # Ambil data mutasi spesifik bulan dan tahun yang diminta
        statement_data = get_user_mutations(current_user.id, month=req_month, year=req_year)
        pdf_buffer = generate_monthly_statement_pdf(current_user, req_month, req_year, statement_data)

        filename = f"Rekening_Koran_iPay_{req_year}_{req_month:02d}_{current_user.id}.pdf"
        return send_file(
            pdf_buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=filename
        )
    except Exception as err:
        print(f"[DOWNLOAD MUTASI PDF ERROR]: {err}")
        traceback.print_exc()
        flash(f"Gagal mengunduh Rekening Koran: {str(err)}", "error")
        return redirect(url_for('user.informasi'))



# --- ROUTE PROMO BUNDLING PRODUK ---
@user_bp.route('/bundling')
def bundling_promo():
    """Halaman Publik & Member untuk Promo Bundling Produk."""
    from app.models.bundling import PromoBundle
    raw_bundles = PromoBundle.query.filter_by(is_active=True).order_by(PromoBundle.id.desc()).all()
    
    active_bundles = []
    user_obj = current_user if current_user.is_authenticated else None
    for b in raw_bundles:
        info = b.calculate_prices(user_obj)
        if info['is_available']:
            active_bundles.append({
                'bundle': b,
                'info': info
            })
            
    return render_template('user/bundling.html', bundles=active_bundles)


# --- ROUTE PRODUK CUAN (SEMUA CUAN & DINAMIS PROVIDER) ---
@user_bp.route('/cuan')
@user_bp.route('/cuan/')
@login_required
def semua_cuan():
    """Halaman Utama / Katalog Semua Produk Cuan Operator."""
    from app.models.product import Product
    from app.services.setting_service import is_vip_reseller_enabled

    operator_list = [
        {
            'key': 'telkomsel',
            'name': 'Telkomsel Cuan',
            'logo': 'T',
            'color': '#E11D48',
            'bg_light': '#ffe4e6',
            'badge': 'Margin Tinggi',
            'tagline': 'Combo Sakti & Internet Murah',
            'desc': 'Jalur promo kuota Telkomsel dengan margin keuntungan maksimal.',
            'url': '/cuan/telkomsel'
        },
        {
            'key': 'xl',
            'name': 'XL & AXIS Cuan',
            'logo': 'XL',
            'color': '#10B981',
            'bg_light': '#d1fae5',
            'badge': 'Paling Laris',
            'tagline': 'Xtra Combo Flex & AIGO Spesial',
            'desc': 'Paket data XL dan AXIS harga spesial khusus nomor pelanggan.',
            'url': '/cuan/xl'
        },
        {
            'key': 'isat',
            'name': 'Indosat Only4U',
            'logo': 'im3',
            'color': '#F59E0B',
            'bg_light': '#fef3c7',
            'badge': 'Super Hemat',
            'tagline': 'Freedom Internet & Only4U',
            'desc': 'Hot promo personalisasi kartu Indosat Ooredoo Hutchison.',
            'url': '/cuan/isat'
        },
        {
            'key': 'tri',
            'name': 'Tri Cuan',
            'logo': '3',
            'color': '#EF4444',
            'bg_light': '#fee2e2',
            'badge': 'Promo Murah',
            'tagline': 'Happy & AON Kuota Spesial',
            'desc': 'Pilihan paket hemat Tri masa aktif panjang & kuota melimpah.',
            'url': '/cuan/tri'
        },
        {
            'key': 'byu',
            'name': 'by.U Cuan',
            'logo': 'by.U',
            'color': '#3B82F6',
            'bg_light': '#dbeafe',
            'badge': 'Spesial Diskon',
            'tagline': 'Kuota Yang Bikin Kaget',
            'desc': 'Paket internet serba hemat provider serba digital by.U.',
            'url': '/cuan/byu'
        }
    ]

    featured_cuan = []
    try:
        from sqlalchemy import or_
        cuan_q = Product.query.filter(Product.is_active == True)
        if not is_vip_reseller_enabled():
            cuan_q = cuan_q.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))

        # Hanya ambil dari 5 provider yang memiliki jalur promo cuan resmi
        cuan_prov_conds = [
            Product.brand.ilike('%Telkomsel%'), Product.brand.ilike('%Tsel%'),
            Product.brand.ilike('%XL%'), Product.brand.ilike('%Axis%'),
            Product.brand.ilike('%Indosat%'), Product.brand.ilike('%Isat%'), Product.brand.ilike('%IM3%'),
            Product.brand.ilike('%Tri%'), Product.brand.ilike('%Three%'),
            Product.brand.ilike('%By.U%'), Product.brand.ilike('%Byu%')
        ]

        sample_prods = cuan_q.filter(or_(*cuan_prov_conds))\
            .filter(Product.category.ilike('%Data%') | Product.name.ilike('%Combo%') | Product.name.ilike('%Akrab%') | Product.name.ilike('%Only%') | Product.name.ilike('%Sakti%'))\
            .filter(Product.sell_price >= 10000, Product.sell_price <= 65000)\
            .limit(8).all()

        def _resolve_cuan_target(brand, name):
            combo = (str(brand or '') + ' ' + str(name or '')).upper()
            if any(x in combo for x in ['BY.U', 'BYU']):
                return '/cuan/byu', 'by.U'
            elif any(x in combo for x in ['TELKOMSEL', 'TSEL', 'SIMPATI', 'AS', 'LOOP']):
                return '/cuan/telkomsel', 'Telkomsel'
            elif any(x in combo for x in ['XL', 'AXIS', 'AIGO']):
                return '/cuan/xl', 'XL & Axis'
            elif any(x in combo for x in ['INDOSAT', 'ISAT', 'IM3', 'MENTARI']):
                return '/cuan/isat', 'Indosat'
            elif any(x in combo for x in ['TRI', 'THREE']):
                return '/cuan/tri', 'Tri'
            return '/cuan', 'Operator'

        for p in sample_prods:
            cuan_url, prov_label = _resolve_cuan_target(p.brand, p.name)
            featured_cuan.append({
                'sku': p.sku_code,
                'name': p.name,
                'brand': p.brand,
                'price': get_user_product_price(current_user, p),
                'category': p.category,
                'cuan_url': cuan_url,
                'provider_label': prov_label
            })
    except Exception:
        featured_cuan = []

    return render_template('user/cuan_hub.html',
                           operator_list=operator_list,
                           featured_cuan=featured_cuan)


@user_bp.route('/cuan/<provider>')
@login_required
def produk_cuan(provider):
    providers = {
        'telkomsel': {'title': 'TELKOMSEL CUAN', 'logo': 'T', 'color': '#E11D48', 'placeholder': '08123456789', 'label': 'Telkomsel'},
        'xl': {'title': 'XL & AXIS CUAN', 'logo': 'XL', 'color': '#10B981', 'placeholder': '081912345678', 'label': 'XL/AXIS'},
        'isat': {'title': 'INDOSAT CUAN', 'logo': 'im3', 'color': '#F59E0B', 'placeholder': '085712345678', 'label': 'Indosat'},
        'tri': {'title': 'TRI CUAN', 'logo': '3', 'color': '#EF4444', 'placeholder': '089612345678', 'label': 'Tri'},
        'byu': {'title': 'BY.U CUAN', 'logo': 'by.U', 'color': '#3B82F6', 'placeholder': '085112345678', 'label': 'by.U'}
    }
    data = providers.get(str(provider or '').lower())
    if not data:
        from flask import redirect, url_for
        return redirect(url_for('user.semua_cuan'))
    return render_template('user/cuan.html', data=data)
# ---------------------------------


























# --- API PENCARIAN PRODUK CUAN ---
@user_bp.route('/api/search_cuan_live/<provider>/<nohp>', methods=['GET'])
def api_search_cuan_live(provider, nohp):
    import random
    from flask import jsonify
    from app.models.product import Product
    
    # 1. VALIDASI PANJANG NOMOR (Anti-Spam / Nomor Asal)
    if not nohp.isdigit() or len(nohp) < 10 or len(nohp) > 15:
        return jsonify({'status': 'error', 'message': 'Format nomor HP tidak valid.'})

    provider = provider.lower()
    prefix = nohp[:4]
    
    # Kumpulan Prefix Lengkap Operator Indonesia
    prefix_tsel = ['0811','0812','0813','0821','0822','0823','0852','0853','0851']
    prefix_xl = ['0817','0818','0819','0859','0877','0878']
    prefix_axis = ['0831','0832','0833','0838']
    prefix_isat = ['0814','0815','0816','0855','0856','0857','0858']
    prefix_tri = ['0895','0896','0897','0898','0899']

    target_brands = []
    
    # 2. GERBANG VALIDASI KETAT (CROSS-BLOCKING LOGIC)
    if provider == 'telkomsel':
        if prefix not in prefix_tsel:
            return jsonify({'status': 'error', 'message': 'Gagal: Nomor yang dimasukkan bukan nomor Telkomsel.'})
        target_brands = ['TELKOMSEL', 'TSEL']
        
    elif provider == 'byu':
        if prefix not in prefix_tsel: # By.u menggunakan blok 0851 Telkomsel
            return jsonify({'status': 'error', 'message': 'Gagal: Nomor yang dimasukkan bukan nomor By.U.'})
        target_brands = ['BY.U', 'BYU']
        
    elif provider == 'xl':
        # Halaman XL & Axis digabung, izinkan kedua prefix tersebut
        if prefix in prefix_xl:
            target_brands = ['XL']
        elif prefix in prefix_axis:
            target_brands = ['AXIS']
        else:
            return jsonify({'status': 'error', 'message': 'Gagal: Nomor yang dimasukkan bukan nomor XL atau AXIS.'})
            
    elif provider == 'isat':
        if prefix not in prefix_isat:
            return jsonify({'status': 'error', 'message': 'Gagal: Nomor yang dimasukkan bukan nomor Indosat.'})
        target_brands = ['INDOSAT', 'ISAT']
        
    elif provider == 'tri':
        if prefix not in prefix_tri:
            return jsonify({'status': 'error', 'message': 'Gagal: Nomor yang dimasukkan bukan nomor Tri (3).'})
        target_brands = ['THREE', 'TRI']
        
    else:
        return jsonify({'status': 'error', 'message': 'Provider tidak dikenali sistem.'})

    # 3. PROSES PENGAMBILAN DATA (Aman dari kebocoran nomor silang)
    try:
        from app.services.setting_service import is_vip_reseller_enabled
        cuan_q = Product.query.filter(Product.is_active == True)
        if not is_vip_reseller_enabled():
            cuan_q = cuan_q.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        all_products = cuan_q.all()
        valid_products = []
        
        for p in all_products:
            brand = str(p.brand).upper()
            name = str(p.name).upper()
            
            if any(b in brand for b in target_brands) or any(b in name for b in target_brands):
                
                # Filter tambahan untuk memastikan XL dan Axis tidak tertukar di database
                if 'XL' in target_brands and 'AXIS' not in target_brands and 'AXIS' in name: continue
                if 'AXIS' in target_brands and 'XL' not in target_brands and 'XL' in name: continue
                if 'TELKOMSEL' in target_brands and ('BY.U' in name or 'BYU' in name): continue
                if ('BY.U' in target_brands or 'BYU' in target_brands) and 'TELKOMSEL' in name and 'BY.U' not in name: continue
                
                # Buang fitur cek, pulsa biasa, masa aktif
                if any(x in name for x in ['CEK', 'PULSA', 'MASA AKTIF', 'INFO', 'INQUIRY', 'TRANSFER']):
                    continue
                
                # Ambil rentang harga menengah (10rb - 75rb)
                if 10000 <= p.sell_price <= 75000:
                    valid_products.append(p)
                    
        # Fallback cadangan
        if len(valid_products) < 5:
            valid_products = [p for p in all_products if (any(b in str(p.brand).upper() for b in target_brands) or any(b in str(p.name).upper() for b in target_brands)) and not any(x in str(p.name).upper() for x in ['CEK', 'PULSA', 'MASA AKTIF'])]

        selected = random.sample(valid_products, min(len(valid_products), 6))
        selected = sorted(selected, key=lambda x: x.sell_price)
        
        result = []
        for p in selected:
            cat = 'PROMO SPESIAL'
            if 'DATA' in str(p.category).upper() or 'DATA' in str(p.name).upper(): cat = 'PAKET DATA'
            elif 'VOUCHER' in str(p.category).upper() or 'VOUCHER' in str(p.name).upper(): cat = 'VOUCHER'
            elif 'AKRAB' in str(p.name).upper(): cat = 'PAKET AKRAB'
            
            result.append({
                'sku': p.sku_code,
                'name': p.name,
                'price': get_user_product_price(current_user, p),
                'category': cat,
                'type': 'prepaid',
                'desc': getattr(p, 'description', 'Deskripsi tidak tersedia untuk paket ini.')
            })
            
        if not result:
            return jsonify({'status': 'error', 'message': 'Promo sedang tidak tersedia untuk nomor ini.'})
            
        return jsonify({'status': 'success', 'data': result})
    except Exception as e:
        return jsonify({'status': 'error', 'message': 'Terjadi kesalahan sistem.'})

# ==========================================
# FITUR POIN MEMBER & KLAIM TAHUNAN
# ==========================================
def _render_rules_markdown(md_text):
    """Konversi sederhana dan aman format teks/markdown aturan ke HTML."""
    if not md_text:
        return "<p>Belum ada aturan poin yang ditetapkan.</p>"
    import html
    import re
    
    lines = md_text.strip().split('\n')
    html_lines = []
    in_list = False
    
    for line in lines:
        line_str = line.strip()
        if not line_str:
            if in_list:
                html_lines.append('</ul>')
                in_list = False
            continue
            
        # Heading ### atau ##
        if line_str.startswith('###'):
            if in_list: html_lines.append('</ul>'); in_list = False
            title = html.escape(line_str.replace('###', '').strip())
            html_lines.append(f'<h4 style="margin: 14px 0 8px 0; color: #1e293b; font-weight: 800; font-size: 13px;">{title}</h4>')
        elif line_str.startswith('##'):
            if in_list: html_lines.append('</ul>'); in_list = False
            title = html.escape(line_str.replace('##', '').strip())
            html_lines.append(f'<h3 style="margin: 16px 0 10px 0; color: #00877a; font-weight: 900; font-size: 14px;">{title}</h3>')
        # List bullet '-' atau '*'
        elif line_str.startswith('-') or line_str.startswith('*'):
            if not in_list:
                html_lines.append('<ul style="padding-left: 18px; margin-bottom: 10px;">')
                in_list = True
            content = line_str[1:].strip()
            # Parse bold **text**
            content = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html.escape(content))
            html_lines.append(f'<li style="margin-bottom: 6px;">{content}</li>')
        # Numbered list '1.'
        elif re.match(r'^\d+\.', line_str):
            if in_list: html_lines.append('</ul>'); in_list = False
            content = re.sub(r'^\d+\.\s*', '', line_str)
            content = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html.escape(content))
            html_lines.append(f'<p style="margin-bottom: 8px; font-weight: 700; color: #1e293b;">{line_str[:3]} {content}</p>')
        else:
            if in_list: html_lines.append('</ul>'); in_list = False
            content = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html.escape(line_str))
            html_lines.append(f'<p style="margin-bottom: 8px;">{content}</p>')
            
    if in_list:
        html_lines.append('</ul>')
        
    return '\n'.join(html_lines)


@user_bp.route('/poin')
def poin_member():
    """Halaman Informasi & Klaim Poin Member dengan Skema Mutasi Rapi & Paginasi Cerdas."""
    from flask import redirect, url_for, flash, request, jsonify
    from datetime import datetime, timedelta
    from sqlalchemy import func
    from app.models.setting import Setting
    from app.models.point_log import PointLog

    if not current_user.is_authenticated:
        flash('Silakan masuk terlebih dahulu untuk melihat poin Anda.', 'info')
        return redirect(url_for('auth.login'))

    # 1. Parameter Poin dari Database Setting
    rate_set = Setting.query.filter_by(key='point_rate').first()
    point_rate = float(rate_set.value) if rate_set and rate_set.value else 1.0

    start_set = Setting.query.filter_by(key='point_claim_start_day').first()
    start_day = int(start_set.value) if start_set and start_set.value and start_set.value.isdigit() else 1

    end_set = Setting.query.filter_by(key='point_claim_end_day').first()
    end_day = int(end_set.value) if end_set and end_set.value and end_set.value.isdigit() else 7

    force_set = Setting.query.filter_by(key='point_claim_force_open').first()
    force_open = (force_set.value == '1') if force_set else False

    rules_set = Setting.query.filter_by(key='point_rules_content').first()
    raw_rules = rules_set.value if rules_set and rules_set.value else ''
    rules_content = _render_rules_markdown(raw_rules)

    # 2. Cek Periode Klaim (1 s/d 7 Januari setiap tahun)
    now = datetime.now()
    is_january_window = (now.month == 1 and start_day <= now.day <= end_day)
    is_claim_active = is_january_window or force_open

    # 3. Keterangan Periode Klaim Berikutnya
    if now.month == 1 and now.day < start_day:
        next_claim_text = f"{start_day} - {end_day} Januari {now.year}"
    elif now.month == 1 and now.day <= end_day:
        next_claim_text = f"Sedang Berlangsung ({start_day} - {end_day} Januari {now.year})"
    else:
        next_claim_text = f"{start_day} - {end_day} Januari {now.year + 1}"

    user_points = int(current_user.points or 0)
    estimated_balance = user_points * point_rate

    # 4. Ringkasan Statistik Akumulasi Poin Member (Index-Optimized)
    total_earned = db.session.query(func.coalesce(func.sum(PointLog.points), 0))\
        .filter(PointLog.user_id == current_user.id, PointLog.points > 0).scalar() or 0
    total_claimed = db.session.query(func.coalesce(func.sum(PointLog.points), 0))\
        .filter(PointLog.user_id == current_user.id, PointLog.points < 0).scalar() or 0
    total_logs_count = PointLog.query.filter_by(user_id=current_user.id).count()

    # 5. Pilihan Filter Bulan Dinamis (6 Bulan Terakhir)
    indo_months = {
        1: 'Januari', 2: 'Februari', 3: 'Maret', 4: 'April', 5: 'Mei', 6: 'Juni',
        7: 'Juli', 8: 'Agustus', 9: 'September', 10: 'Oktober', 11: 'November', 12: 'Desember'
    }
    available_months = []
    for i in range(6):
        y = now.year
        m = now.month - i
        while m <= 0:
            m += 12
            y -= 1
        m_val = f"{y:04d}-{m:02d}"
        m_label = f"{indo_months.get(m, '')} {y}"
        available_months.append({'value': m_val, 'label': m_label})

    # 6. Parameter Paginasi & Filter
    page = request.args.get('page', 1, type=int)
    filter_type = request.args.get('type', 'all')  # all, earn, claim, adjust
    selected_month = request.args.get('month', 'all')
    search_q = request.args.get('q', '').strip()

    query = PointLog.query.filter_by(user_id=current_user.id)
    if filter_type == 'earn':
        query = query.filter(PointLog.points > 0)
    elif filter_type == 'claim':
        query = query.filter(PointLog.points < 0)
    elif filter_type == 'adjust':
        query = query.filter(PointLog.type == 'ADMIN_ADJUST')

    if selected_month and selected_month != 'all':
        try:
            from calendar import monthrange
            sy, sm = map(int, selected_month.split('-'))
            _, slast = monthrange(sy, sm)
            s_dt = datetime(sy, sm, 1, 0, 0, 0)
            e_dt = datetime(sy, sm, slast, 23, 59, 59)
            query = query.filter(PointLog.created_at >= s_dt, PointLog.created_at <= e_dt)
        except Exception:
            pass

    if search_q:
        query = query.filter(PointLog.description.ilike(f'%{search_q}%'))

    per_page = 15
    pagination = query.order_by(PointLog.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
    point_logs = pagination.items

    # 7. Helper Format Item Mutasi & Pengelompokan Tanggal Rapi
    def _format_item(log):
        dt = log.created_at
        if dt:
            today = datetime.now().date()
            ldate = dt.date()
            if ldate == today:
                date_group = "Hari Ini"
            elif ldate == today - timedelta(days=1):
                date_group = "Kemarin"
            else:
                date_group = f"{dt.day} {indo_months.get(dt.month, '')} {dt.year}"
            time_str = dt.strftime('%H:%M')
            full_date = f"{dt.day} {indo_months.get(dt.month, '')[:3]} {dt.year}, {time_str} WIB"
        else:
            date_group = "Lainnya"
            time_str = "-"
            full_date = "-"

        type_title = "Reward Transaksi PPOB"
        type_icon = "fa-shopping-cart"
        type_color = "#10b981"
        if log.type == 'CLAIM_TO_SALDO':
            type_title = "Klaim Poin ke Saldo"
            type_icon = "fa-gift"
            type_color = "#0284c7"
        elif log.type == 'ADMIN_ADJUST':
            type_title = "Penyesuaian Admin"
            type_icon = "fa-user-shield"
            type_color = "#f59e0b"
        elif log.points < 0:
            type_title = "Penukaran Poin"
            type_icon = "fa-arrow-down"
            type_color = "#ef4444"

        return {
            'id': log.id,
            'type': log.type,
            'type_title': type_title,
            'type_icon': type_icon,
            'type_color': type_color,
            'points': log.points,
            'points_formatted': ("+" if log.points > 0 else "") + f"{log.points:,}".replace(',', '.'),
            'description': log.description or '-',
            'date_group': date_group,
            'time_str': time_str,
            'full_date': full_date,
            'is_plus': log.points > 0
        }

    formatted_items = [_format_item(l) for l in point_logs]

    # Cek jika AJAX request untuk perpindahan halaman / filter instan tanpa reload
    if request.args.get('ajax') == '1' or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({
            'status': 'success',
            'items': formatted_items,
            'page': pagination.page,
            'total_pages': pagination.pages or 1,
            'total_items': pagination.total,
            'has_prev': pagination.has_prev,
            'has_next': pagination.has_next,
            'per_page': per_page
        })

    return render_template('user/poin.html',
                           user_points=user_points,
                           point_rate=int(point_rate) if point_rate.is_integer() else point_rate,
                           estimated_balance=estimated_balance,
                           is_claim_active=is_claim_active,
                           next_claim_text=next_claim_text,
                           rules_content=rules_content,
                           point_logs=point_logs,
                           formatted_items=formatted_items,
                           pagination=pagination,
                           total_earned=total_earned,
                           total_claimed_abs=abs(total_claimed),
                           total_logs_count=total_logs_count,
                           available_months=available_months,
                           current_filter=filter_type,
                           current_month=selected_month,
                           search_q=search_q)


@user_bp.route('/poin/claim', methods=['POST'])
@csrf.exempt
def claim_poin_action():
    """Memproses klaim poin member menjadi saldo akun (Hanya 1-7 Januari / Testing Mode)."""
    from flask import jsonify
    from datetime import datetime
    from app.models.setting import Setting
    from app.models.point_log import PointLog
    from app.models.user import User

    if not current_user.is_authenticated:
        return jsonify({'status': 'error', 'message': 'Sesi login telah berakhir. Silakan login kembali.'}), 401

    # 1. Verifikasi Periode Klaim
    start_set = Setting.query.filter_by(key='point_claim_start_day').first()
    start_day = int(start_set.value) if start_set and start_set.value and start_set.value.isdigit() else 1

    end_set = Setting.query.filter_by(key='point_claim_end_day').first()
    end_day = int(end_set.value) if end_set and end_set.value and end_set.value.isdigit() else 7

    force_set = Setting.query.filter_by(key='point_claim_force_open').first()
    force_open = (force_set.value == '1') if force_set else False

    now = datetime.now()
    is_january_window = (now.month == 1 and start_day <= now.day <= end_day)
    is_claim_active = is_january_window or force_open

    if not is_claim_active:
        return jsonify({
            'status': 'error',
            'message': f'Klaim poin hanya dapat dilakukan pada 1 minggu pertama bulan Januari ({start_day} - {end_day} Januari). Poin Anda aman dan otomatis terakumulasi untuk tahun depan!'
        }), 400

    # 2. Cek Saldo Poin Member dengan Locking Baris DB
    try:
        user = User.query.filter_by(id=current_user.id).with_for_update().first()
        current_pts = int(user.points or 0)
        
        if current_pts <= 0:
            return jsonify({'status': 'error', 'message': 'Anda belum memiliki poin untuk diklaim.'}), 400

        rate_set = Setting.query.filter_by(key='point_rate').first()
        point_rate = float(rate_set.value) if rate_set and rate_set.value else 1.0

        saldo_didapat = current_pts * point_rate
        
        # 3. Update Saldo Utama & Reset Poin
        user.balance = (user.balance or 0.0) + saldo_didapat
        user.points = 0

        # 4. Catat Mutasi Log Poin
        log = PointLog(
            user_id=user.id,
            type='CLAIM_TO_SALDO',
            points=-current_pts,
            balance_added=saldo_didapat,
            description=f'Klaim {current_pts:,} Poin menjadi Saldo Utama Rp {saldo_didapat:,.0f}'
        )
        db.session.add(log)
        db.session.commit()

        # Kirim notifikasi asinkron ke Admin / Bot Notifikasi Telegram
        try:
            from app.services.telegram_service import async_send_point_claim_notification
            async_send_point_claim_notification(
                user_name=user.name,
                user_phone=user.phone,
                user_id=user.id,
                points_redeemed=current_pts,
                saldo_added=saldo_didapat,
                new_balance=float(user.balance or 0.0),
                point_rate=point_rate
            )
        except Exception as e_notif:
            print(f"[POINT NOTIF ERR] Gagal trigger notifikasi klaim poin: {e_notif}")

        return jsonify({
            'status': 'success',
            'message': f'Selamat! {current_pts:,} Poin berhasil diklaim dan saldo Anda bertambah Rp {saldo_didapat:,.0f}.'
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': f'Gagal memproses klaim: {str(e)}'}), 500


# ==========================================
# PUSAT DEPOSIT SALDO (QRIS & MANUAL E-WALLET)
# ==========================================
@user_bp.route('/deposit')
def deposit():
    """Halaman pengisian saldo dengan pilihan QRIS otomatis & Transfer Manual E-Wallet."""
    if not current_user.is_authenticated:
        from flask import flash, redirect, url_for
        flash('Silakan login terlebih dahulu untuk melakukan deposit.', 'warning')
        return redirect(url_for('user.dashboard'))

    from app.models.transaction import Transaction
    from dotenv import load_dotenv
    from app.services.setting_service import is_payment_gateway_enabled, get_active_payment_gateway
    active_pg = get_active_payment_gateway()
    is_pg_active = is_payment_gateway_enabled()
    # QRIS Barcode (Pakasir) hanya aktif jika gateway aktif adalah pakasir
    is_qris_pg_active = is_pg_active and (active_pg == 'pakasir')
    gateway_name = 'Pakasir QRIS (Instan 24 Jam)'

    # Ambil 5 riwayat deposit terakhir milik user
    recent_deposits = Transaction.query.filter(
        Transaction.user_id == current_user.id,
        Transaction.sku_code.in_(['DEPOSIT_SALDO', 'DEPOSIT_MANUAL'])
    ).order_by(Transaction.id.desc()).limit(5).all()

    from app.services.setting_service import get_manual_deposit_settings
    depo_settings = get_manual_deposit_settings()

    # Cek apakah user memiliki tiket deposit E-Wallet otomatis yang masih pending (aktif dalam 30 menit)
    active_dana_ticket = None
    cutoff_30m = datetime.utcnow() - timedelta(minutes=30)
    pending_ewallet = Transaction.query.filter(
        Transaction.user_id == current_user.id,
        Transaction.sku_code == 'DEPOSIT_MANUAL',
        Transaction.payment_method.in_(['dana_auto', 'gopay_auto', 'shopeepay_auto', 'shopee_auto']),
        Transaction.status == 'PENDING',
        Transaction.created_at >= cutoff_30m
    ).order_by(Transaction.id.desc()).first()

    if pending_ewallet:
        from datetime import timezone
        import re
        expires_at = pending_ewallet.created_at + timedelta(minutes=30)
        expires_epoch = int(expires_at.replace(tzinfo=timezone.utc).timestamp())
        
        wa_raw = depo_settings.get('wa_target') or "081775700114"
        clean_wa = re.sub(r'[^0-9]', '', str(wa_raw))
        if clean_wa.startswith('0'):
            clean_wa = '62' + clean_wa[1:]
        elif not clean_wa.startswith('62') and clean_wa:
            clean_wa = '62' + clean_wa
        if not clean_wa:
            clean_wa = '6281775700114'

        pm = str(pending_ewallet.payment_method or '').lower()
        if 'gopay' in pm:
            ew_type = 'GOPAY'
            default_num = depo_settings.get('gopay_number') or "081775700114"
            default_nm = depo_settings.get('gopay_name') or "GarudaTel / Kasir"
        elif 'shopee' in pm:
            ew_type = 'SHOPEEPAY'
            default_num = depo_settings.get('shopee_number') or "081775700114"
            default_nm = depo_settings.get('shopee_name') or "GarudaTel / Kasir"
        else:
            ew_type = 'DANA'
            default_num = depo_settings.get('dana_number') or "081775700114"
            default_nm = depo_settings.get('dana_name') or "GarudaTel / Kasir"

        active_dana_ticket = {
            'ref_id': pending_ewallet.ref_id,
            'total_transfer': int(pending_ewallet.amount or 0),
            'ewallet_type': ew_type,
            'dest_number': pending_ewallet.target_number or default_num,
            'dest_name': default_nm,
            'expires_epoch': expires_epoch,
            'clean_wa': clean_wa
        }

    return render_template('user/deposit.html',
                           active_pg=active_pg,
                           is_pg_active=is_pg_active,
                           is_qris_pg_active=is_qris_pg_active,
                           gateway_name=gateway_name,
                           recent_deposits=recent_deposits,
                           depo_settings=depo_settings,
                           active_dana_ticket=active_dana_ticket)


@user_bp.route('/deposit/manual', methods=['POST'])
@csrf.exempt
def deposit_manual_action():
    """Memproses pengajuan deposit transfer E-Wallet (DANA Otomatis via J1 Ace atau ShopeePay/GoPay)."""
    from flask import jsonify, request
    import random
    import time
    import re
    from urllib.parse import quote
    from app.models.transaction import Transaction
    from app.services.setting_service import get_manual_deposit_settings

    if not current_user.is_authenticated:
        return jsonify({'status': 'error', 'message': 'Silakan login terlebih dahulu.'}), 401

    depo_settings = get_manual_deposit_settings()
    if str(depo_settings.get('is_active', '1')) == '0':
        return jsonify({'status': 'error', 'message': 'Metode transfer manual sedang dinonaktifkan sementara oleh admin. Silakan gunakan QRIS Otomatis.'}), 400

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    nominal_raw = data.get('nominal') or data.get('amount')
    ewallet_type = (data.get('ewallet_type') or 'DANA').upper().strip()

    try:
        nominal = int(float(nominal_raw))
    except (ValueError, TypeError):
        return jsonify({'status': 'error', 'message': 'Nominal tidak valid.'}), 400

    if nominal < 5000:
        return jsonify({'status': 'error', 'message': 'Minimal deposit adalah Rp 5.000.'}), 400

    # Nomor WA admin tujuan konfirmasi
    wa_raw = depo_settings.get('wa_target') or "081775700114"
    clean_wa = re.sub(r'[^0-9]', '', str(wa_raw))
    if clean_wa.startswith('0'):
        clean_wa = '62' + clean_wa[1:]
    elif not clean_wa.startswith('62') and clean_wa:
        clean_wa = '62' + clean_wa
    if not clean_wa:
        clean_wa = '6281775700114'

    user_name = getattr(current_user, 'name', 'Member')
    user_phone = getattr(current_user, 'phone', '-')
    from app.services.setting_service import get_store_name
    current_store = get_store_name()

    # 1. E-WALLET OTOMATIS: HANYA DANA (Verifikasi HP Samsung J1 Ace via PayHook)
    if ewallet_type == 'DANA':
        from app.services.dana_mutasi_service import create_dana_deposit_ticket
        success, msg, ticket_data = create_dana_deposit_ticket(current_user.id, nominal)
        if not success:
            return jsonify({'status': 'error', 'message': msg}), 400

        wa_message = (
            f"Halo Admin {current_store}, kendala tiket deposit otomatis DANA:\n\n"
            f"• Nama Akun: {user_name}\n"
            f"• No. WhatsApp: {user_phone}\n"
            f"• Ref ID: {ticket_data['ref_id']}\n"
            f"• Total Transfer: Rp {ticket_data['total_transfer']:,}\n"
            f"• Tujuan DANA: {ticket_data['dest_number']} a.n {ticket_data['dest_name']}\n\n"
            f"Mohon bantuannya admin. Terima kasih!"
        )
        wa_url = f"https://wa.me/{clean_wa}?text={quote(wa_message)}"

        return jsonify({
            'status': 'success',
            'is_auto': True,
            'ref_id': ticket_data['ref_id'],
            'nominal': ticket_data['nominal'],
            'unique_code': ticket_data['unique_code'],
            'total_transfer': ticket_data['total_transfer'],
            'ewallet_type': 'DANA',
            'ewallet_dest': ticket_data['dest_number'],
            'ewallet_owner': ticket_data['dest_name'],
            'expires_epoch': ticket_data['expires_epoch'],
            'expires_at_str': ticket_data['expires_at_str'],
            'wa_url': wa_url,
            'wa_web_url': wa_url,
            'message': 'Tiket deposit DANA otomatis berhasil dibuat.'
        }), 200

    # 2. METODE TRANSFER MANUAL: SHOPEEPAY & GOPAY (Konfirmasi Admin via WhatsApp)
    if nominal < 10000:
        return jsonify({'status': 'error', 'message': 'Minimal deposit transfer manual adalah Rp 10.000.'}), 400

    unique_code = random.randint(10, 150)
    total_transfer = nominal + unique_code
    ref_id = f"DEP-MANUAL-{int(time.time())}{random.randint(100, 999)}"

    if ewallet_type == 'SHOPEEPAY':
        ewallet_dest = depo_settings.get('shopee_number') or "081775700114"
        ewallet_owner = depo_settings.get('shopee_name') or "GarudaTel / Kasir"
    else:
        ewallet_type = 'GOPAY'
        ewallet_dest = depo_settings.get('gopay_number') or "081775700114"
        ewallet_owner = depo_settings.get('gopay_name') or "GarudaTel / Kasir"

    trx = Transaction(
        ref_id=ref_id,
        user_id=current_user.id,
        sku_code='DEPOSIT_MANUAL',
        product_name=f'Deposit Manual {ewallet_type}',
        target_number=getattr(current_user, 'phone', None) or ewallet_dest,
        amount=nominal,
        payment_method='manual_ewallet',
        payment_status='UNPAID',
        status='PENDING',
        is_prepaid=True,
        sn=f'Kode Unik: {unique_code:02d} | Total: Rp {total_transfer:,} | Rek: {ewallet_dest} ({ewallet_type})'
    )
    db.session.add(trx)
    db.session.commit()

    from app.services.telegram_service import async_send_trx_notification
    async_send_trx_notification(trx, title="PENGAJUAN DEPOSIT MANUAL")

    wa_message = (
        f"Halo Admin {current_store}, saya ingin konfirmasi deposit manual E-Wallet:\n\n"
        f"• Nama Akun: {user_name}\n"
        f"• No. WhatsApp: {user_phone}\n"
        f"• Nominal Saldo: Rp {nominal:,.0f}\n"
        f"• Kode Unik: {unique_code:02d}\n"
        f"• TOTAL TRANSFER: Rp {total_transfer:,.0f}\n"
        f"• Metode / Tujuan: {ewallet_type} ({ewallet_dest} a.n {ewallet_owner})\n"
        f"• Ref ID: {ref_id}\n\n"
        f"Saya sudah mentransfer sesuai jumlah total di atas. Mohon segera dicek dan disetujui. Terima kasih!"
    )
    wa_url = f"whatsapp://send?phone={clean_wa}&text={quote(wa_message)}"
    wa_web_url = f"https://wa.me/{clean_wa}?text={quote(wa_message)}"

    return jsonify({
        'status': 'success',
        'is_auto': False,
        'ref_id': ref_id,
        'nominal': nominal,
        'unique_code': f"{unique_code:02d}",
        'total_transfer': total_transfer,
        'ewallet_type': ewallet_type,
        'ewallet_dest': ewallet_dest,
        'ewallet_owner': ewallet_owner,
        'wa_url': wa_url,
        'wa_web_url': wa_web_url,
        'message': 'Pengajuan deposit manual berhasil dibuat.'
    }), 200


@user_bp.route('/deposit/status/<ref_id>')
def deposit_status_action(ref_id):
    """Mengecek status tiket deposit (polling live untuk browser member)."""
    from flask import jsonify
    from app.services.dana_mutasi_service import check_deposit_ticket_status

    user_id = current_user.id if current_user.is_authenticated else None
    result = check_deposit_ticket_status(ref_id, user_id=user_id)
    return jsonify(result)


@user_bp.route('/deposit/cancel/<ref_id>', methods=['POST'])
@csrf.exempt
def deposit_cancel_action(ref_id):
    """Membatalkan tiket deposit pending (Tombol 'Batalkan Trx')."""
    from flask import jsonify
    from app.services.dana_mutasi_service import cancel_deposit_ticket

    if not current_user.is_authenticated:
        return jsonify({'status': 'error', 'message': 'Silakan login terlebih dahulu.'}), 401

    ok, msg = cancel_deposit_ticket(ref_id, user_id=current_user.id)
    if ok:
        return jsonify({'status': 'success', 'message': msg})
    return jsonify({'status': 'error', 'message': msg}), 400


@user_bp.route('/muslimtrack')
@user_bp.route('/scan')
@user_bp.route('/dailytracker')
@user_bp.route('/tracker')
def muslimtrack():
    """Halaman Moeslim Daily Tracker Pro (Native In-App Super-App)"""
    return render_template('muslimtrack/index.html')


# ==========================================
# API MOESLEM DAILY TRACKER (CLOUD SYNC PER-USER)
# ==========================================
@user_bp.route('/api/muslimtrack/day', methods=['GET'])
def api_muslimtrack_get_day():
    """
    Mengambil rekaman amalan harian untuk tanggal tertentu.
    Jika guest (belum login), mengembalikan status unauthenticated sehingga data tidak disimpan di cloud.
    """
    from datetime import datetime
    date_str = request.args.get('date')
    if not date_str:
        date_str = datetime.now().strftime('%Y-%m-%d')

    if not current_user.is_authenticated:
        return jsonify({
            'logged_in': False,
            'date': date_str,
            'data': {},
            'journal': '',
            'score': 0,
            'message': 'Mode Tamu: Anda belum login. Amalan tidak tersimpan di cloud.'
        }), 200

    from app.models.muslim_track import MuslimTrackRecord
    record = MuslimTrackRecord.query.filter_by(user_id=current_user.id, date=date_str).first()
    if record:
        return jsonify({
            'logged_in': True,
            'date': record.date,
            'data': record.get_habits(),
            'journal': record.journal or '',
            'score': record.score or 0,
            'updated_at': record.updated_at.strftime('%Y-%m-%d %H:%M:%S') if record.updated_at else None
        }), 200

    return jsonify({
        'logged_in': True,
        'date': date_str,
        'data': {},
        'journal': '',
        'score': 0,
        'updated_at': None
    }), 200


@user_bp.route('/api/muslimtrack/save', methods=['POST'])
@csrf.exempt
def api_muslimtrack_save():
    """
    Menyimpan atau memperbarui data amalan dan jurnal harian akun pengguna terdaftar.
    Jika belum login (mode tamu), menolak penyimpanan dan memberitahukan frontend.
    """
    from datetime import datetime
    if not current_user.is_authenticated:
        return jsonify({
            'success': False,
            'guest': True,
            'message': 'Mode Tamu: Data amalan tidak disimpan. Silakan masuk akun terlebih dahulu agar riwayat Anda tersimpan rapi.'
        }), 401

    payload = request.get_json(silent=True) or {}
    date_str = payload.get('date')
    if not date_str:
        return jsonify({'success': False, 'message': 'Parameter tanggal (date) wajib diisi.'}), 400

    habits_data = payload.get('habits_data')
    journal = payload.get('journal')
    score = payload.get('score', 0)

    try:
        score = int(score)
    except (ValueError, TypeError):
        score = 0

    from app.models.muslim_track import MuslimTrackRecord
    record = MuslimTrackRecord.query.filter_by(user_id=current_user.id, date=date_str).first()
    if not record:
        record = MuslimTrackRecord(
            user_id=current_user.id,
            date=date_str,
            score=score
        )
        if habits_data is not None:
            record.set_habits(habits_data)
        if journal is not None:
            record.journal = journal
        db.session.add(record)
    else:
        if habits_data is not None:
            record.set_habits(habits_data)
        if journal is not None:
            record.journal = journal
        if 'score' in payload:
            record.score = score
        record.updated_at = datetime.utcnow()

    db.session.commit()

    return jsonify({
        'success': True,
        'message': 'Tersimpan di Akun ☁️',
        'date': date_str,
        'score': record.score,
        'updated_at': record.updated_at.strftime('%Y-%m-%d %H:%M:%S') if record.updated_at else None
    }), 200


@user_bp.route('/api/muslimtrack/summary', methods=['GET'])
def api_muslimtrack_summary():
    """
    Mengambil data rekap mingguan dan kalender bulanan akun pengguna terdaftar.
    Menghitung streak secara akurat langsung dari database cloud.
    """
    from datetime import datetime, timedelta
    if not current_user.is_authenticated:
        return jsonify({
            'logged_in': False,
            'streak': 0,
            'weekly_scores': [0, 0, 0, 0, 0, 0, 0],
            'monthly_data': {}
        }), 200

    from app.models.muslim_track import MuslimTrackRecord

    today = datetime.now().date()
    # Rekap 7 hari terakhir
    weekly_scores = []
    for i in range(6, -1, -1):
        d_str = (today - timedelta(days=i)).strftime('%Y-%m-%d')
        rec = MuslimTrackRecord.query.filter_by(user_id=current_user.id, date=d_str).first()
        weekly_scores.append(rec.score if rec else 0)

    # Rekap bulan aktif
    current_month_prefix = today.strftime('%Y-%m')
    records_month = MuslimTrackRecord.query.filter(
        MuslimTrackRecord.user_id == current_user.id,
        MuslimTrackRecord.date.like(f'{current_month_prefix}%')
    ).all()
    monthly_data = {r.date: r.score for r in records_month}

    # Hitung streak harian dari database (hari ke belakang tanpa putus)
    streak = 0
    today_rec = MuslimTrackRecord.query.filter_by(user_id=current_user.id, date=today.strftime('%Y-%m-%d')).first()
    if today_rec and today_rec.score >= 50:
        start_streak_day = today
    else:
        yesterday = today - timedelta(days=1)
        yesterday_rec = MuslimTrackRecord.query.filter_by(user_id=current_user.id, date=yesterday.strftime('%Y-%m-%d')).first()
        if yesterday_rec and yesterday_rec.score >= 50:
            start_streak_day = yesterday
        else:
            start_streak_day = None

    if start_streak_day:
        cur_d = start_streak_day
        while True:
            cur_d_str = cur_d.strftime('%Y-%m-%d')
            rec = MuslimTrackRecord.query.filter_by(user_id=current_user.id, date=cur_d_str).first()
            if rec and rec.score >= 50:
                streak += 1
                cur_d -= timedelta(days=1)
            else:
                break

    return jsonify({
        'logged_in': True,
        'streak': streak,
        'weekly_scores': weekly_scores,
        'monthly_data': monthly_data
    }), 200


@user_bp.route('/api/muslimtrack/reset', methods=['POST'])
@csrf.exempt
def api_muslimtrack_reset():
    """
    Mereset semua data tracking milik akun yang sedang login dari database server.
    """
    if not current_user.is_authenticated:
        return jsonify({'success': False, 'message': 'Akses ditolak. Silakan login terlebih dahulu.'}), 401

    from app.models.muslim_track import MuslimTrackRecord
    deleted_count = MuslimTrackRecord.query.filter_by(user_id=current_user.id).delete()
    db.session.commit()

    return jsonify({
        'success': True,
        'message': f'Berhasil mereset data tracker akun ({deleted_count} hari dihapus).'
    }), 200


@user_bp.route('/api/muslimtrack/export', methods=['GET'])
def api_muslimtrack_export():
    """
    Mengekspor seluruh riwayat tracker akun yang sedang login ke file JSON untuk backup.
    """
    from datetime import datetime
    if not current_user.is_authenticated:
        return jsonify({'success': False, 'message': 'Akses ditolak.'}), 401

    from app.models.muslim_track import MuslimTrackRecord
    records = MuslimTrackRecord.query.filter_by(user_id=current_user.id).order_by(MuslimTrackRecord.date.asc()).all()
    
    export_dict = {}
    for r in records:
        export_dict[r.date] = {
            'data': r.get_habits(),
            'journal': r.journal or '',
            'score': r.score or 0,
            'updated_at': r.updated_at.strftime('%Y-%m-%d %H:%M:%S') if r.updated_at else None
        }

    return jsonify({
        'user_id': current_user.id,
        'user_name': current_user.name,
        'exported_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'total_records': len(records),
        'records': export_dict
    }), 200


# ==========================================
# RUTE NOTIFIKASI & PENGUMUMAN USER
# ==========================================
@user_bp.route('/notifikasi')
def notifikasi():
    """Halaman Pusat Notifikasi Pengguna"""
    user_id = current_user.id if current_user.is_authenticated else None
    notifs, unread_count, read_ids = get_user_notifications(user_id)
    return render_template('user/notifikasi.html',
                           notifications=notifs,
                           unread_count=unread_count,
                           read_ids=read_ids)


@user_bp.route('/api/notifikasi/unread-count', methods=['GET'])
def notifikasi_unread_count():
    """Mengambil jumlah notifikasi belum dibaca & daftar item terbaru untuk sinkronisasi badge PWA."""
    user_id = current_user.id if current_user.is_authenticated else None
    notifs, unread_count, read_ids = get_user_notifications(user_id)
    unread_items = [
        {
            'id': n.id,
            'title': n.title,
            'message': n.message,
            'type': n.type,
            'link': n.link or '/notifikasi',
            'created_at': n.created_at.strftime('%Y-%m-%d %H:%M:%S') if n.created_at else ''
        }
        for n in notifs if n.id not in read_ids
    ][:10]
    return jsonify({
        'success': True,
        'unread_count': unread_count,
        'unread_items': unread_items
    })


@user_bp.route('/api/notifikasi/read-all', methods=['POST'])
@csrf.exempt
def notifikasi_read_all():
    """Menandai semua notifikasi aktif telah dibaca untuk menghilangkan titik/angka badge."""
    from app.models.notification import NotificationRead
    if not current_user.is_authenticated:
        visible_notifs, _, _ = get_user_notifications(None)
        session['guest_read_notif_ids'] = [n.id for n in visible_notifs]
        session.modified = True
        return jsonify({'success': True, 'unread_count': 0})

    visible_notifs, _, read_ids = get_user_notifications(current_user.id)
    for n in visible_notifs:
        if n.id not in read_ids:
            nr = NotificationRead(user_id=current_user.id, notification_id=n.id)
            db.session.add(nr)

    db.session.commit()
    return jsonify({'success': True, 'unread_count': 0})


@user_bp.route('/api/notifikasi/<int:id>/read', methods=['POST'])
@csrf.exempt
def notifikasi_read_single(id):
    """Menandai satu notifikasi spesifik telah dibaca."""
    if not current_user.is_authenticated:
        guest_list = session.get('guest_read_notif_ids', [])
        if not isinstance(guest_list, list):
            guest_list = []
        if id not in guest_list:
            guest_list.append(id)
            session['guest_read_notif_ids'] = guest_list
            session.modified = True
        _, unread_count, _ = get_user_notifications(None)
        return jsonify({'success': True, 'unread_count': unread_count})

    from app.models.notification import NotificationRead
    exists = NotificationRead.query.filter_by(user_id=current_user.id, notification_id=id).first()
    if not exists:
        nr = NotificationRead(user_id=current_user.id, notification_id=id)
        db.session.add(nr)
        db.session.commit()

    _, unread_count, _ = get_user_notifications(current_user.id)
    return jsonify({'success': True, 'unread_count': unread_count})


# ==========================================
# RUTE TIKET CS TELEGRAM (BOT 1 CS)
# ==========================================
CS_RANDOM_AUTO_REPLIES = [
    "Baik kak segera kami cek.. tunggu ya 🙏",
    "Siap bos.. wait kami cek transaksinya ditunggu di halaman riwayat ya.. 👍",
    "ok kak siap kami cek dulu silahkan tunggu update laporannya di halalam riwayat ya.. ✨",
    "Halo kak, laporan sudah kami terima dan sedang diproses tim CS. Silahkan cek berkala di halaman riwayat ya.. 🙏",
    "Siap kak! Kendala transaksi sedang dicek ke provider. Ditunggu laporannya di halaman riwayat ya bos 👍",
    "Baik kak, pesan keluhan sudah diteruskan ke sistem CS kami. Mohon ditunggu updatenya di halaman riwayat ya kak 😊"
]


@user_bp.route('/tiket')
@user_bp.route('/bantuan')
@user_bp.route('/cs')
def bantuan():
    """Halaman Tiket Bantuan & CS Pengguna"""
    from app.models.support_ticket import SupportTicket
    from datetime import datetime, timedelta
    selected_ref = request.args.get('ref', '').strip()
    search_ticket = request.args.get('cari_tiket', '').strip()
    recent_trxs = []
    selected_trx = None
    user_tickets = []
    tracked_ticket = None

    if current_user.is_authenticated:
        from app.models.transaction import Transaction

        # 1. Dropdown Transaksi Bermasalah: HANYA 7 HARI TERAKHIR
        seven_days_ago = datetime.utcnow() - timedelta(days=7)
        recent_trxs = Transaction.query.filter(
            Transaction.user_id == current_user.id,
            Transaction.created_at >= seven_days_ago
        ).order_by(Transaction.created_at.desc()).all()

        # Deteksi tiket yang telah dibuat untuk transaksi-transaksi ini
        user_all_tickets = SupportTicket.query.filter_by(user_id=current_user.id).all()
        trx_ticket_status = {}
        for st in user_all_tickets:
            if st.transaction_id:
                if st.status in ['RESOLVED', 'CLOSED']:
                    trx_ticket_status[st.transaction_id] = 'CLOSED'
                elif st.status in ['OPEN', 'PROCESS'] and trx_ticket_status.get(st.transaction_id) != 'CLOSED':
                    trx_ticket_status[st.transaction_id] = 'ACTIVE'

        for t in recent_trxs:
            t.ticket_closed = (trx_ticket_status.get(t.id) == 'CLOSED')
            t.ticket_active = (trx_ticket_status.get(t.id) == 'ACTIVE')

        if selected_ref:
            selected_trx = Transaction.query.filter_by(user_id=current_user.id, ref_id=selected_ref).first()
            if selected_trx:
                selected_trx.ticket_closed = (trx_ticket_status.get(selected_trx.id) == 'CLOSED')
                selected_trx.ticket_active = (trx_ticket_status.get(selected_trx.id) == 'ACTIVE')

        # 2. Daftar Tiket Aktif Pengguna: HANYA STATUS OPEN & PROCESS (Tiket Selesai / Ditutup Tidak Ditampilkan)
        user_tickets = SupportTicket.query.filter(
            SupportTicket.user_id == current_user.id,
            SupportTicket.status.in_(['OPEN', 'PROCESS'])
        ).order_by(SupportTicket.created_at.desc()).all()

    if search_ticket:
        clean_search = search_ticket.replace('#', '').strip()
        tracked_ticket = SupportTicket.query.filter(
            (SupportTicket.ticket_number == clean_search) | 
            (SupportTicket.ticket_number.ilike(f"%{clean_search}%"))
        ).first()

    return render_template('user/bantuan.html',
                           recent_trxs=recent_trxs,
                           selected_ref=selected_ref,
                           selected_trx=selected_trx,
                           user_tickets=user_tickets,
                           tracked_ticket=tracked_ticket,
                           search_ticket=search_ticket)


@user_bp.route('/api/tiket/<ticket_number>')
def api_get_ticket_detail(ticket_number):
    """Mengambil status terbaru dan balasan manual/otomatis suatu tiket."""
    from app.models.support_ticket import SupportTicket
    clean_num = ticket_number.replace('#', '').strip()
    ticket = SupportTicket.query.filter(
        (SupportTicket.ticket_number == clean_num) | 
        (SupportTicket.ticket_number.ilike(f"%{clean_num}%"))
    ).first()
    if not ticket:
        return jsonify({'success': False, 'message': 'Tiket tidak ditemukan'}), 404

    trx_data = None
    if ticket.transaction:
        t = ticket.transaction
        trx_data = {
            'ref_id': t.ref_id,
            'product_name': t.product_name or 'Produk',
            'target_number': t.target_number or '-',
            'amount': t.amount,
            'status': t.status,
            'sn': t.sn or '-'
        }

    return jsonify({
        'success': True,
        'ticket_number': ticket.ticket_number,
        'status': ticket.status,
        'category': ticket.category,
        'message': ticket.message,
        'created_at_wib': ticket.created_at_wib,
        'cs_reply': ticket.cs_reply,
        'cs_replied_at_wib': ticket.cs_replied_at_wib,
        'admin_reply': ticket.admin_reply,
        'admin_replied_at_wib': ticket.admin_replied_at_wib,
        'admin_name': ticket.admin_name or 'Admin CS',
        'has_admin_reply': bool(ticket.admin_reply),
        'transaction': trx_data
    })


@user_bp.route('/api/tiket/user-tickets')
def api_user_tickets():
    """Mengambil daftar status tiket user terbaru untuk live auto-polling (hanya status OPEN & PROCESS)."""
    if not current_user.is_authenticated:
        return jsonify({'success': True, 'tickets': []})

    from app.models.support_ticket import SupportTicket
    tickets = SupportTicket.query.filter(
        SupportTicket.user_id == current_user.id,
        SupportTicket.status.in_(['OPEN', 'PROCESS'])
    ).order_by(SupportTicket.created_at.desc()).all()

    data = []
    for t in tickets:
        data.append({
            'ticket_number': t.ticket_number,
            'status': t.status,
            'category': t.category,
            'message': t.message,
            'created_at_wib': t.created_at_wib,
            'cs_reply': t.cs_reply,
            'cs_replied_at_wib': t.cs_replied_at_wib,
            'admin_reply': t.admin_reply,
            'admin_replied_at_wib': t.admin_replied_at_wib,
            'admin_name': t.admin_name or 'Admin CS',
            'has_admin_reply': bool(t.admin_reply)
        })

    return jsonify({'success': True, 'tickets': data})


@user_bp.route('/api/user/recent-transactions')
def api_recent_transactions():
    """Mengambil riwayat transaksi user untuk pemilih dropdown tiket CS (7 hari terakhir)."""
    if not current_user.is_authenticated:
        return jsonify({'transactions': []})

    from app.models.transaction import Transaction
    from app.models.support_ticket import SupportTicket
    from datetime import datetime, timedelta

    seven_days_ago = datetime.utcnow() - timedelta(days=7)
    trxs = Transaction.query.filter(
        Transaction.user_id == current_user.id,
        Transaction.created_at >= seven_days_ago
    ).order_by(Transaction.created_at.desc()).all()

    user_all_tickets = SupportTicket.query.filter_by(user_id=current_user.id).all()
    trx_ticket_status = {}
    for st in user_all_tickets:
        if st.transaction_id:
            if st.status in ['RESOLVED', 'CLOSED']:
                trx_ticket_status[st.transaction_id] = 'CLOSED'
            elif st.status in ['OPEN', 'PROCESS'] and trx_ticket_status.get(st.transaction_id) != 'CLOSED':
                trx_ticket_status[st.transaction_id] = 'ACTIVE'

    data = [{
        'id': t.id,
        'ref_id': t.ref_id,
        'product_name': t.product_name or 'Produk',
        'target_number': t.target_number or '-',
        'status': t.status,
        'amount': t.amount,
        'date': t.created_at.strftime('%d/%m/%Y %H:%M') if t.created_at else '-',
        'ticket_closed': (trx_ticket_status.get(t.id) == 'CLOSED'),
        'ticket_active': (trx_ticket_status.get(t.id) == 'ACTIVE')
    } for t in trxs]

    return jsonify({'transactions': data})


@user_bp.route('/tiket/kirim', methods=['GET', 'POST'])
@csrf.exempt
def kirim_tiket():
    """Menerima keluhan pengguna, mencatat tiket, mengirim ke Bot 1 CS Telegram, dan memberikan balasan otomatis."""
    if request.method == 'GET':
        return redirect(url_for('user.bantuan'))

    from app.models.support_ticket import SupportTicket
    from app.models.transaction import Transaction
    from app.models.notification import Notification
    from app.services.telegram_service import send_cs_ticket
    import random

    user_name = request.form.get('user_name', '').strip()
    user_phone = request.form.get('user_phone', '').strip()
    category = request.form.get('category', 'Transaksi Bermasalah').strip()
    message = request.form.get('message', '').strip()
    transaction_ref = request.form.get('transaction_ref', '').strip()

    if current_user.is_authenticated:
        if not user_name:
            user_name = current_user.name
        if not user_phone:
            user_phone = current_user.phone

    if not user_name or not user_phone or not message:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
            return jsonify({'success': False, 'message': 'Mohon lengkapi nama, nomor telepon, dan detail pesan keluhan Anda.'}), 400
        flash('Mohon lengkapi nama, nomor telepon, dan detail pesan keluhan Anda.', 'warning')
        return redirect(request.referrer or url_for('user.bantuan'))

    trx = None
    if transaction_ref and transaction_ref != 'NONE':
        trx = Transaction.query.filter_by(ref_id=transaction_ref).first()
        if not trx and transaction_ref.isdigit():
            trx = Transaction.query.get(int(transaction_ref))

    # Pilih jawaban ramah acak dari CS
    chosen_reply = random.choice(CS_RANDOM_AUTO_REPLIES)

    ticket_num = SupportTicket.generate_ticket_number()
    ticket = SupportTicket(
        ticket_number=ticket_num,
        user_id=current_user.id if current_user.is_authenticated else None,
        user_name=user_name,
        user_phone=user_phone,
        transaction_id=trx.id if trx else None,
        category=category,
        message=message,
        status='OPEN',
        cs_reply=chosen_reply,
        cs_replied_at=datetime.utcnow()
    )
    db.session.add(ticket)
    db.session.commit()

    # Kirim langsung ke Bot 1 : CS & Balas Inbox di Telegram
    sent_ok, tg_msg = send_cs_ticket(ticket, trx)

    # Tambahkan notifikasi in-app untuk pengguna
    if current_user.is_authenticated:
        try:
            notif = Notification(
                title=f"Tiket #{ticket.ticket_number} Diterima",
                message=chosen_reply,
                type='info',
                link='/bantuan',
                target_user_id=current_user.id,
                is_broadcast=False
            )
            db.session.add(notif)
        except Exception:
            pass

    db.session.commit()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
        return jsonify({
            'success': True,
            'ticket_number': ticket.ticket_number,
            'telegram_sent': sent_ok,
            'auto_reply': chosen_reply,
            'message': 'Tiket berhasil dikirim ke Tim CS!'
        })

    flash(f'✅ Tiket #{ticket.ticket_number} berhasil dikirim! Balasan CS: "{chosen_reply}"', 'success')
    return redirect(url_for('user.bantuan', ticket_success=ticket.ticket_number))


@user_bp.route('/inquiry/pln', methods=['POST'])
@user_bp.route('/api/inquiry/pln', methods=['POST'])
@csrf.exempt
def inquiry_pln_route():
    """Endpoint pengecekan nama pelanggan PLN Token / Tagihan secara online."""
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    customer_no = data.get('customer_no') or data.get('id_pelanggan') or data.get('nomor') or ''
    if not customer_no:
        return jsonify({'status': 'error', 'message': 'ID Pelanggan / Nomor Meter PLN wajib diisi'}), 400

    from app.services.digiflazz import inquiry_pln, is_pln_cutoff_time, get_pln_cutoff_message
    if is_pln_cutoff_time():
        return jsonify({
            'status': 'error',
            'success': False,
            'is_cutoff': True,
            'message': get_pln_cutoff_message()
        }), 400

    ok, res_data, msg = inquiry_pln(customer_no)
    if ok:
        return jsonify({
            'status': 'success',
            'success': True,
            'name': res_data.get('name'),
            'segment_power': res_data.get('segment_power'),
            'subscriber_id': res_data.get('subscriber_id'),
            'data': res_data,
            'message': msg
        }), 200
    else:
        return jsonify({
            'status': 'error',
            'success': False,
            'data': res_data,
            'message': msg
        }), 400


# ==============================================================================
# FITUR KUNCI PERANGKAT KASIR & MANAJEMEN CABANG (EKSKLUSIF VIP)
# ==============================================================================

@user_bp.route('/vip/devices')
@login_required
def vip_devices():
    """Halaman Dashboard Kunci Perangkat Kasir & Laporan Saldo Multi-Cabang."""
    if not current_user.is_vip_active():
        flash("Fitur Kunci Kasir & Multi-Cabang hanya tersedia untuk akun VIP aktif.", "warning")
        return redirect(url_for('user.upgrade_account'))

    from app.models.trusted_device import TrustedDevice
    from app.services.device_service import get_branch_usage_report

    period = request.args.get('period', 'today')
    if period not in ['today', 'month', 'all']:
        period = 'today'

    # Daftar semua perangkat terdaftar (kecuali yang telah dihapus)
    devices = TrustedDevice.query.filter(
        TrustedDevice.user_id == current_user.id,
        TrustedDevice.status != 'deleted'
    ).order_by(TrustedDevice.created_at.desc()).all()

    # Laporan pemakaian saldo per cabang
    report = get_branch_usage_report(current_user.id, period=period)

    # Deteksi perangkat browser saat ini
    current_device_uuid = request.cookies.get('gt_device_token')
    current_device = None
    if current_device_uuid:
        current_device = TrustedDevice.query.filter_by(user_id=current_user.id, device_uuid=current_device_uuid).first()

    # Total saldo yang sedang dialokasikan di seluruh cabang kasir
    total_branch_balance = sum((d.branch_balance or 0.0) for d in devices if d.status == 'approved')

    return render_template(
        'user/devices.html',
        devices=devices,
        report=report,
        period=period,
        current_device=current_device,
        current_device_uuid=current_device_uuid,
        is_lock_enabled=bool(current_user.is_device_lock_enabled),
        total_branch_balance=total_branch_balance
    )


@user_bp.route('/vip/device/register', methods=['POST'])
@login_required
@csrf.exempt
def register_device():
    """AJAX endpoint untuk pendaftaran perangkat kasir baru."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP yang dapat menggunakan fitur ini.'}), 403

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    device_name = data.get('device_name', '').strip()
    device_uuid = data.get('device_uuid', '').strip()
    device_info = data.get('device_info', '') or request.user_agent.string
    ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
    base_url = request.host_url

    from app.services.device_service import register_device_request
    ok, dev, msg = register_device_request(
        user=current_user,
        device_uuid=device_uuid,
        device_name=device_name,
        user_agent=device_info,
        ip_address=ip_address,
        base_url=base_url
    )

    if ok:
        return jsonify({
            'status': 'success',
            'message': msg,
            'device_uuid': dev.device_uuid,
            'device_name': dev.device_name
        }), 200
    else:
        return jsonify({'status': 'error', 'message': msg}), 400


@user_bp.route('/vip/device/check-status/<device_uuid>')
def check_device_status(device_uuid):
    """Polling status otorisasi perangkat kasir dari browser."""
    from app.models.trusted_device import TrustedDevice
    device = TrustedDevice.query.filter_by(device_uuid=device_uuid).first()
    if not device:
        return jsonify({'status': 'not_found', 'is_approved': False}), 404

    return jsonify({
        'status': device.status,
        'device_name': device.device_name,
        'is_approved': (device.status == 'approved')
    }), 200


@user_bp.route('/vip/device/approve/<token>')
def approve_device_route(token):
    """Endpoint 1-klik persetujuan dari WhatsApp Owner."""
    from app.services.device_service import approve_device_by_token
    ok, dev, msg = approve_device_by_token(token)
    return render_template(
        'user/device_approval_result.html',
        success=ok,
        device=dev,
        message=msg,
        action='approve'
    )


@user_bp.route('/vip/device/reject/<token>')
def reject_device_route(token):
    """Endpoint 1-klik penolakan dari WhatsApp Owner."""
    from app.services.device_service import reject_device_by_token
    ok, dev, msg = reject_device_by_token(token)
    return render_template(
        'user/device_approval_result.html',
        success=ok,
        device=dev,
        message=msg,
        action='reject'
    )


@user_bp.route('/vip/device/toggle-lock', methods=['POST'])
@login_required
@csrf.exempt
def toggle_device_lock_route():
    """AJAX endpoint untuk mengaktifkan/menonaktifkan sakelar Kunci Kasir Toko."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP yang dapat mengatur fitur ini.'}), 403

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    enabled = data.get('enabled')
    if enabled is None:
        enabled = not current_user.is_device_lock_enabled
    else:
        enabled = str(enabled).lower() in ['true', '1', 'yes']

    from app.services.device_service import toggle_device_lock
    ok, msg = toggle_device_lock(current_user, enabled)
    return jsonify({
        'status': 'success' if ok else 'error',
        'is_locked': current_user.is_device_lock_enabled,
        'message': msg
    })


@user_bp.route('/vip/device/revoke/<int:device_id>', methods=['POST'])
@login_required
@csrf.exempt
def revoke_device_route(device_id):
    """Mencabut izin transaksi untuk perangkat kasir tertentu."""
    from app.services.device_service import revoke_device
    ok, msg = revoke_device(current_user.id, device_id)
    if request.is_json:
        return jsonify({'status': 'success' if ok else 'error', 'message': msg})
    flash(msg, 'success' if ok else 'danger')
    return redirect(url_for('user.vip_devices'))


@user_bp.route('/vip/device/approve-manual/<int:device_id>', methods=['POST'])
@login_required
@csrf.exempt
def approve_device_manual_route(device_id):
    """Otorisasi manual perangkat kasir langsung dari dashboard VIP."""
    from app.services.device_service import approve_device_manual
    ok, msg = approve_device_manual(current_user.id, device_id)
    if request.is_json:
        return jsonify({'status': 'success' if ok else 'error', 'message': msg})
    flash(msg, 'success' if ok else 'danger')
    return redirect(url_for('user.vip_devices'))


@user_bp.route('/vip/device/create', methods=['POST'])
@login_required
@csrf.exempt
def create_branch_cashier_route():
    """Owner VIP membuat cabang kasir baru beserta PIN dan link aktivasi."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP aktif yang dapat membuat Cabang Kasir.'}), 403

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    branch_name = data.get('branch_name', '').strip()
    pin = data.get('pin', '').strip()
    daily_limit = data.get('daily_limit', 0)
    is_24_raw = data.get('is_24_hours')
    is_24_hours = (str(is_24_raw).lower() in ['true', '1', 'yes']) if is_24_raw is not None else False
    hours_start = None if is_24_hours else (data.get('hours_start') or None)
    hours_end = None if is_24_hours else (data.get('hours_end') or None)
    base_url = request.host_url

    from app.services.device_service import create_branch_cashier
    ok, dev, act_url, msg = create_branch_cashier(
        user=current_user,
        branch_name=branch_name,
        pin=pin,
        daily_limit=daily_limit,
        hours_start=hours_start,
        hours_end=hours_end,
        is_24_hours=is_24_hours,
        base_url=base_url
    )

    if ok:
        return jsonify({
            'status': 'success',
            'message': msg,
            'device_id': dev.id,
            'device_name': dev.device_name,
            'activation_url': act_url
        }), 200
    else:
        return jsonify({'status': 'error', 'message': msg}), 400


@user_bp.route('/vip/device/update/<int:device_id>', methods=['POST'])
@login_required
@csrf.exempt
def update_branch_settings_route(device_id):
    """Owner VIP mengubah nama cabang, reset PIN, atau mengubah limit harian/jam kerja."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP aktif yang dapat mengatur Cabang Kasir.'}), 403

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    branch_name = data.get('branch_name')
    new_pin = data.get('new_pin')
    daily_limit = data.get('daily_limit')
    
    is_24_raw = data.get('is_24_hours')
    if is_24_raw is not None:
        is_24_hours = str(is_24_raw).lower() in ['true', '1', 'yes']
    else:
        is_24_hours = None

    hours_start = None if is_24_hours else data.get('hours_start')
    hours_end = None if is_24_hours else data.get('hours_end')

    from app.services.device_service import update_branch_settings
    ok, msg = update_branch_settings(
        user_id=current_user.id,
        device_id=device_id,
        branch_name=branch_name,
        new_pin=new_pin,
        daily_limit=daily_limit,
        hours_start=hours_start,
        hours_end=hours_end,
        is_24_hours=is_24_hours
    )

    if ok:
        return jsonify({'status': 'success', 'message': msg}), 200
    else:
        return jsonify({'status': 'error', 'message': msg}), 400


@user_bp.route('/vip/device/activation-link/<int:device_id>', methods=['GET'])
@login_required
def get_activation_link_route(device_id):
    """Menghasilkan link aktivasi baru untuk cabang kasir."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP aktif yang dapat mengakses tautan ini.'}), 403

    from app.services.device_service import regenerate_activation_link
    ok, act_url, msg = regenerate_activation_link(current_user.id, device_id, base_url=request.host_url)

    if ok:
        return jsonify({'status': 'success', 'activation_url': act_url, 'message': msg}), 200
    else:
        return jsonify({'status': 'error', 'message': msg}), 400


@user_bp.route('/vip/device/transfer-balance', methods=['POST'])
@login_required
@csrf.exempt
def transfer_balance_to_branch_route():
    """Owner mentransfer saldo utama ke saldo kasir cabang."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP aktif yang dapat mentransfer saldo cabang.'}), 403

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    device_id = data.get('device_id')
    amount = data.get('amount')
    shift_name = data.get('shift_name')

    from app.services.device_service import transfer_balance_to_branch
    ok, msg = transfer_balance_to_branch(current_user.id, device_id, amount, shift_name=shift_name)
    if ok:
        return jsonify({'status': 'success', 'message': msg, 'owner_balance': current_user.balance}), 200
    return jsonify({'status': 'error', 'message': msg}), 400


@user_bp.route('/vip/device/withdraw-balance', methods=['POST'])
@login_required
@csrf.exempt
def withdraw_balance_from_branch_route():
    """Owner menarik saldo cabang kembali ke saldo utama Owner."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP aktif yang dapat menarik saldo cabang.'}), 403

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    device_id = data.get('device_id')
    amount = data.get('amount')

    from app.services.device_service import withdraw_balance_from_branch
    ok, msg = withdraw_balance_from_branch(current_user.id, device_id, amount)
    if ok:
        return jsonify({'status': 'success', 'message': msg, 'owner_balance': current_user.balance}), 200
    return jsonify({'status': 'error', 'message': msg}), 400


@user_bp.route('/vip/device/delete/<int:device_id>', methods=['POST'])
@login_required
@csrf.exempt
def delete_device_route(device_id):
    """Menghapus cabang kasir secara aman (soft-delete) oleh Owner VIP."""
    if not current_user.is_vip_active():
        return jsonify({'status': 'error', 'message': 'Hanya akun VIP aktif yang dapat menghapus cabang kasir.'}), 403

    from app.services.device_service import delete_branch_cashier
    ok, msg = delete_branch_cashier(current_user.id, device_id)
    if ok:
        return jsonify({'status': 'success', 'message': msg, 'owner_balance': current_user.balance}), 200
    return jsonify({'status': 'error', 'message': msg}), 400


# ==========================================
# DOKUMEN RESMI & SOP PANDUAN MITRA
# ==========================================
@user_bp.route('/download/sop-paket-data')
def download_sop_paket_data():
    """
    Mengunduh file resmi PDF SOP Transaksi Paket Data & Masa Aktif.
    Jika diakses langsung dari dalam WebView APK yang belum mendukung unduhan eksternal,
    tampilkan halaman SOP interaktif lengkap dengan tombol salin tautan unduhan & cek update APK.
    """
    ua = request.headers.get('User-Agent', '')
    is_raw = request.args.get('raw') == '1' or request.args.get('direct') == '1'

    if 'IPAY_NATIVE_APP' in ua and not is_raw:
        return render_template('docs/sop_paket_data.html', is_download_helper=True)

    docs_dir = os.path.join(BASE_DIR, 'app', 'static', 'docs')
    filename = 'SOP_Transaksi_Paket_Data.pdf'
    return send_from_directory(
        docs_dir,
        filename,
        as_attachment=True,
        download_name='SOP_Transaksi_Paket_Data_IPAY.pdf'
    )


@user_bp.route('/download/apk')
@user_bp.route('/download/app')
def download_apk():
    # 0. Trigger background sync otomatis jika rilis baru tersedia di GitHub (non-blocking)
    try:
        from app.services.apk_sync_service import trigger_background_sync_if_needed
        trigger_background_sync_if_needed(interval_seconds=3600)
    except Exception:
        pass
    """
    Mengunduh file resmi APK Android IPAY versi terbaru.
    Prioritas:
    1. Mencari file APK lokal terbaru di app/static/apk/ berdasarkan mtime (waktu modifikasi teranyar).
    2. Fallback build lokal Flutter jika ada.
    3. Fallback direct binary asset GitHub Releases (langsung trigger download file, tanpa buka web repo).
    """
    apk_dir = os.path.join(BASE_DIR, 'app', 'static', 'apk')
    os.makedirs(apk_dir, exist_ok=True)

    selected_filename = None
    latest_mtime = 0

    # 1. Cari seluruh file APK di app/static/apk dan pilih yang paling baru berdasarkan mtime
    if os.path.isdir(apk_dir):
        for fname in os.listdir(apk_dir):
            if fname.lower().endswith('.apk'):
                fpath = os.path.join(apk_dir, fname)
                if os.path.isfile(fpath):
                    mtime = os.path.getmtime(fpath)
                    if mtime > latest_mtime:
                        latest_mtime = mtime
                        selected_filename = fname

    # 2. Fallback jika belum ada di static tapi ada di build flutter lokal atau root
    if not selected_filename:
        build_paths = [
            os.path.join(BASE_DIR, 'IPAY.apk'),
            os.path.join(BASE_DIR, 'mobile-flutter', 'build', 'app', 'outputs', 'flutter-apk', 'app-release.apk'),
            os.path.join(BASE_DIR, 'mobile-flutter', 'build', 'app', 'outputs', 'apk', 'release', 'app-release.apk')
        ]
        for bp in build_paths:
            if os.path.isfile(bp):
                import shutil
                dest = os.path.join(apk_dir, 'IPAY.apk')
                shutil.copy2(bp, dest)
                selected_filename = 'IPAY.apk'
                break

    # 3. Fallback jika file lokal belum ada di disk: lakukan sync otomatis di tempat
    if not selected_filename:
        try:
            from app.services.apk_sync_service import sync_latest_apk
            ok, _, _ = sync_latest_apk(force=True)
            target_synced = os.path.join(apk_dir, 'IPAY.apk')
            if ok and os.path.isfile(target_synced):
                selected_filename = 'IPAY.apk'
        except Exception:
            pass

    # 4. Jika tetap belum siap, berikan respon aman tanpa membocorkan repo internal
    if not selected_filename or not os.path.isfile(os.path.join(apk_dir, selected_filename)):
        flash("File aplikasi resmi sedang dalam proses persiapan server. Silakan coba kembali dalam 1-2 menit.", "info")
        return redirect(url_for('user.index'))

    response = send_from_directory(
        apk_dir,
        selected_filename,
        as_attachment=True,
        download_name='IPAY.apk',
        mimetype='application/vnd.android.package-archive'
    )
    # Header optimasi download mobile
    response.headers['Cache-Control'] = 'public, max-age=3600'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@user_bp.route('/docs/sop-paket-data')
def preview_sop_paket_data():
    """
    Membuka halaman SOP Transaksi Paket Data & Masa Aktif dalam format HTML responsif
    agar terbaca mulus baik di Browser maupun di dalam WebView APK Android.
    Gunakan ?raw=1 atau ?format=pdf untuk membuka file PDF mentah secara langsung.
    """
    if request.args.get('raw') == '1' or request.args.get('format') == 'pdf':
        docs_dir = os.path.join(BASE_DIR, 'app', 'static', 'docs')
        filename = 'SOP_Transaksi_Paket_Data.pdf'
        return send_from_directory(
            docs_dir,
            filename,
            as_attachment=False
        )
    return render_template('docs/sop_paket_data.html', is_download_helper=False)


@user_bp.route('/syarat-ketentuan')
@user_bp.route('/terms')
@user_bp.route('/snk')
def syarat_ketentuan():
    """Halaman resmi Syarat & Ketentuan Layanan (Terms of Service) dan Pelepasan Tanggung Jawab Hukum."""
    return render_template('legal/syarat_ketentuan.html')


@user_bp.route('/kebijakan-privasi')
@user_bp.route('/privacy-policy')
@user_bp.route('/privacy')
def kebijakan_privasi():
    """Halaman resmi Kebijakan Privasi (Privacy Policy) sesuai UU PDP & Google Play Policy."""
    return render_template('legal/kebijakan_privasi.html')


@user_bp.route('/hapus-akun', methods=['GET', 'POST'])
@user_bp.route('/account-deletion', methods=['GET', 'POST'])
@user_bp.route('/delete-account', methods=['GET', 'POST'])
def hapus_akun():
    """Halaman dan alur permohonan penutupan akun & penghapusan data pengguna (Google Play Account Deletion)."""
    if request.method == 'POST':
        phone = request.form.get('phone', '').strip()
        pin = request.form.get('pin', '').strip()
        reason = request.form.get('reason', 'Permintaan Pengguna').strip()

        target_user = None
        if current_user.is_authenticated:
            target_user = current_user
        elif phone:
            from app.models.user import User
            clean_phone = phone.replace(' ', '').replace('-', '').replace('+62', '0')
            if clean_phone.startswith('62'):
                clean_phone = '0' + clean_phone[2:]
            target_user = User.query.filter((User.phone == phone) | (User.phone == clean_phone)).first()

        if not target_user:
            flash('Akun dengan nomor telepon tersebut tidak ditemukan.', 'danger')
            return redirect(url_for('user.hapus_akun'))

        if not target_user.check_pin(pin):
            flash('PIN verifikasi keamanan salah. Silakan coba kembali atau hubungi CS.', 'danger')
            return redirect(url_for('user.hapus_akun'))

        try:
            target_user.is_active = False
            target_user.current_session_token = None
            db.session.commit()

            if current_user.is_authenticated and current_user.id == target_user.id:
                from flask_login import logout_user
                logout_user()

            flash('Permohonan penutupan akun berhasil diproses. Seluruh kredensial dan akses akun Anda telah dinonaktifkan.', 'success')
            return redirect('/')
        except Exception as e:
            db.session.rollback()
            flash(f'Terjadi kendala saat memproses permohonan: {str(e)}', 'danger')
            return redirect(url_for('user.hapus_akun'))

    return render_template('legal/hapus_akun.html')


# ==========================================
# REST API RESMI UNTUK MOBILE APP NATIVE (FLUTTER)
# ==========================================
@user_bp.route('/api/user/info', methods=['GET'])
@csrf.exempt
def api_user_info():
    """Mengembalikan informasi profil, saldo, dan status sesi pengguna terautentikasi."""
    from app.services.setting_service import get_store_name
    if not current_user.is_authenticated:
        return jsonify({
            'status': 'unauthenticated',
            'is_authenticated': False,
            'message': 'Sesi belum terautentikasi',
            'store_name': get_store_name()
        }), 200

    return jsonify({
        'status': 'success',
        'is_authenticated': True,
        'user': {
            'id': current_user.id,
            'name': current_user.name,
            'phone': current_user.phone,
            'balance': float(current_user.balance or 0.0),
            'points': int(getattr(current_user, 'points', 0) or 0),
            'role': current_user.role,
            'is_vip': current_user.is_vip_active() if hasattr(current_user, 'is_vip_active') else False,
            'store_name': get_store_name(),
            'active_device_name': getattr(current_user, 'active_device_name', None),
            'last_active_at': current_user.last_active_at.isoformat() if getattr(current_user, 'last_active_at', None) else None
        }
    }), 200


@user_bp.route('/api/products/<path:nama_kategori>', methods=['GET'])
@csrf.exempt
def api_get_products_by_category(nama_kategori):
    """
    Mengembalikan daftar produk siap transaksi dalam format JSON murni untuk aplikasi mobile.
    Menggunakan harga tier dinamis (Member/Reseller/VIP) dan validasi cut-off PLN.
    """
    kat = nama_kategori.lower().strip()
    from app.services.setting_service import is_vip_reseller_enabled
    from app.services.digiflazz import is_pln_cutoff_time
    from sqlalchemy import or_

    vip_enabled = is_vip_reseller_enabled()
    is_cutoff = False
    title = nama_kategori.upper()
    db_products = []
    produk_final = []

    if kat == 'pulsa':
        q_pulsa = Product.query.filter(Product.category.ilike('%pulsa%'))
        if not vip_enabled:
            q_pulsa = q_pulsa.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_pulsa.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            if brand_clean == 'BY.U': brand_clean = 'BYU'
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))

    elif kat in ['data', 'paket-data']:
        keywords = ['data', 'kuota', 'paket', 'internet', 'inject', 'internetmax']
        filters = [Product.category.ilike(f'%{kw}%') for kw in keywords]
        q_data = Product.query.filter(or_(*filters))
        if not vip_enabled:
            q_data = q_data.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_data.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            if brand_clean == 'BY.U': brand_clean = 'BYU'
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))

    elif kat in ['pln', 'token-pln', 'listrik']:
        title = 'TOKEN & TAGIHAN PLN'
        is_cutoff = is_pln_cutoff_time()
        q_pln = Product.query.filter(Product.category.ilike('%pln%'))
        if not vip_enabled:
            q_pln = q_pln.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_pln.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            is_pasca = 'PASCA' in (prod.name or '').upper() or 'NONTAGLIS' in (prod.name or '').upper() or 'PASCA' in brand_clean
            kategori_tag = 'PASCABAYAR' if is_pasca else 'PRABAYAR'
            produk_final.append(format_product_dict(prod, current_user, provider_tag=kategori_tag, extra={'brand': brand_clean, 'is_pasca': is_pasca}))

    elif kat in ['emoney', 'e-money', 'wallet']:
        title = 'E-MONEY'
        q_emoney = Product.query.filter(or_(Product.category.ilike('%emoney%'), Product.category.ilike('%e-money%'), Product.category.ilike('%wallet%')))
        if not vip_enabled:
            q_emoney = q_emoney.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_emoney.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))

    else:
        # Fallback pencarian umum
        q_gen = Product.query.filter(or_(Product.category.ilike(f'%{kat}%'), Product.brand.ilike(f'%{kat}%')))
        if not vip_enabled:
            q_gen = q_gen.filter(~Product.brand.ilike('VIP-%'), ~Product.name.ilike('%[VIP]%'))
        db_products = q_gen.order_by(Product.is_active.desc(), Product.sell_price.asc()).all()
        for prod in db_products:
            if getattr(prod, 'last_sync_status', None) == 'OMITTED':
                continue
            brand_clean = (prod.brand or '').replace('VIP-', '').strip().upper()
            produk_final.append(format_product_dict(prod, current_user, provider_tag=brand_clean))

    return jsonify({
        'status': 'success',
        'category': nama_kategori,
        'title': title,
        'is_cutoff': is_cutoff,
        'cutoff_message': 'Biller pusat PLN sedang dalam jadwal pemeliharaan harian (cut off 23:30 - 01:00 WIB). Transaksi PLN dihentikan sementara.' if is_cutoff else None,
        'total': len(produk_final),
        'products': produk_final
    }), 200


# ==============================================================================
# RUTE PWA (PROGRESSIVE WEB APP) iPay
# ==============================================================================
@user_bp.route('/manifest.json')
def pwa_manifest():
    """Menyajikan file Web App Manifest PWA iPay."""
    from flask import current_app, send_from_directory
    return send_from_directory(current_app.static_folder, 'manifest.json', mimetype='application/manifest+json')


@user_bp.route('/sw.js')
def pwa_service_worker():
    """Menyajikan Service Worker PWA iPay dengan scope seluruh root domain."""
    from flask import current_app, send_from_directory, make_response
    resp = make_response(send_from_directory(current_app.static_folder, 'sw.js', mimetype='application/javascript'))
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


@user_bp.route('/offline')
def pwa_offline():
    """Menyajikan halaman fallback saat koneksi internet terputus."""
    return render_template('offline.html')


# ==============================================================================
# INTEGRASI KASIR WEB POS (SSO AUTO-PROVISIONING & ANNOUNCEMENT)
# ==============================================================================
@user_bp.route('/pos-info')
@user_bp.route('/pos/info')
def pos_announcement():
    """
    Menampilkan halaman informasi & showcase lengkap Kasir Offline Native
    yang tersedia eksklusif saat pengguna menginstal Aplikasi Android APK iPay.
    """
    from app.services.setting_service import get_pos_settings
    from app.services.apk_sync_service import get_current_cached_version
    pos_settings = get_pos_settings()
    apk_info = get_current_cached_version()
    return render_template(
        'user/pos_announcement.html',
        pos_settings=pos_settings,
        apk_info=apk_info,
        page_title='Kasir Toko Offline + PPOB - Aplikasi Android IPAY'
    )


@user_bp.route('/pos')
@user_bp.route('/pos/launch')
@login_required
def launch_web_pos():
    """
    Mengarahkan pengguna GarudaTel langsung ke aplikasi Kasir Web POS (Ipay-POS)
    dengan Single Sign-On (SSO) dan auto-provisioning kredensial Merchant API.
    Jika fitur berstatus nonaktif (0), dialihkan ke halaman pengumuman (/pos/info).
    """
    import time
    import hashlib
    import urllib.parse
    from app.models.merchant import MerchantApiKey
    from app.services.merchant_service import generate_merchant_credentials
    from app.services.setting_service import get_pos_settings

    # 1. Periksa status Master Toggle Web POS
    pos_settings = get_pos_settings()
    if pos_settings.get('enabled') != '1':
        return redirect(url_for('user.pos_announcement'))

    # 2. Ambil target URL Web POS produksi dari setting database atau env
    pos_base_url = (pos_settings.get('web_url') or '').strip()
    if not pos_base_url:
        pos_base_url = os.getenv('POS_WEB_URL', '').strip() or 'http://localhost:3000'

    # Proteksi: Jika diakses dari domain produksi (misal ipay.my.id) tetapi URL masih localhost,
    # arahkan ke pengumuman agar tidak terjadi ERR_CONNECTION_REFUSED di perangkat user.
    is_prod_host = 'localhost' not in request.host and '127.0.0.1' not in request.host
    if is_prod_host and ('localhost' in pos_base_url or '127.0.0.1' in pos_base_url):
        flash("Domain server Web POS sedang dikonfigurasi oleh tim teknis. Pratinjau fitur tersedia di bawah.", "info")
        return redirect(url_for('user.pos_announcement'))

    # 3. Pastikan pengguna memiliki Merchant API Key aktif
    mch = MerchantApiKey.query.filter_by(user_id=current_user.id, is_active=True).first()
    if not mch:
        store_default_name = f"Kasir {current_user.name or current_user.phone}"
        mch, err = generate_merchant_credentials(current_user.id, name=store_default_name)
        if err:
            flash(f"Gagal menyiapkan kredensial kasir: {err}", "danger")
            return redirect(url_for('user.dashboard'))

    # 4. Buat One-Time SSO Ticket (berlaku 60 detik) untuk pertukaran kredensial aman
    #    Secret key TIDAK PERNAH terpapar di URL query string browser!
    from app.services.merchant_service import create_sso_ticket
    sso_code = create_sso_ticket(
        mch,
        name=current_user.name or current_user.phone or 'Mitra iPay',
        phone=current_user.phone or ''
    )

    # 5. Susun query parameter SSO yang bersih dan aman
    params = {
        'sso_code': sso_code,
        'sso_merchant': mch.merchant_id,
        'sso_base_url': request.host_url.rstrip('/')
    }

    redirect_url = f"{pos_base_url.rstrip('/')}/?{urllib.parse.urlencode(params)}"
    return redirect(redirect_url)


@user_bp.route('/api/user/recent-contacts', methods=['GET'])
def api_user_recent_contacts():
    """
    Mengembalikan daftar unik nomor tujuan pelanggan terbaru dari riwayat transaksi user
    untuk fitur Buku Kontak & Quick Contact Picker pada halaman transaksi.
    """
    from flask import jsonify
    from app.models.transaction import Transaction

    if not current_user or not current_user.is_authenticated:
        return jsonify({'status': 'ok', 'contacts': []})

    excluded_skus = {
        'DEPOSIT_SALDO', 'DEPOSIT_MANUAL', 'MANUAL_DEDUCTION',
        'COMMISSION_PAYOUT', 'UPGRADE_VIP', 'POINT_REDEEM', 'POINT_CLAIM'
    }
    mode = (request.args.get('mode') or 'phone').strip().lower()

    try:
        rows = (
            Transaction.query
            .filter(Transaction.user_id == current_user.id)
            .order_by(Transaction.created_at.desc())
            .limit(120)
            .all()
        )
        seen = set()
        contacts = []
        for trx in rows:
            if (trx.sku_code or '').upper() in excluded_skus:
                continue
            raw_num = (trx.target_number or '').strip()
            if not raw_num or len(raw_num) < 6:
                continue
            digits = ''.join(ch for ch in raw_num if ch.isdigit())
            if mode == 'phone':
                if digits.startswith('628'):
                    digits = '0' + digits[2:]
                if not digits.startswith('08') or len(digits) < 9 or len(digits) > 15:
                    continue
                key = digits
            else:
                key = digits or raw_num
            if key in seen:
                continue
            seen.add(key)
            contacts.append({
                'number': key,
                'label': (trx.product_name or 'Transaksi').strip(),
                'last_used': trx.created_at_wib
            })
            if len(contacts) >= 30:
                break
        return jsonify({'status': 'ok', 'contacts': contacts})
    except Exception as e:
        return jsonify({'status': 'error', 'contacts': [], 'message': str(e)})


@user_bp.route('/api/fcm/register', methods=['POST'])
@csrf.exempt
def api_fcm_register():
    """
    Mendaftarkan atau menyinkronkan Firebase Cloud Messaging (FCM) Token perangkat Android/Web
    agar pengguna menerima Push Notification real-time (update APK, transaksi, deposit, saldo, promo, CS).
    """
    from flask import jsonify
    from datetime import datetime
    from app.models.push_token import DevicePushToken

    data = request.get_json(silent=True) or request.form or {}
    token = str(data.get('token') or '').strip()
    platform = str(data.get('platform') or 'android').strip().lower()[:20]
    app_version = str(data.get('app_version') or '').strip()[:30] or None
    device_info = str(data.get('device_info') or request.headers.get('User-Agent', ''))[:150] or None

    if not token or len(token) < 20 or len(token) > 255:
        return jsonify({'status': 'error', 'message': 'FCM token tidak valid'}), 400

    uid = current_user.id if (current_user and current_user.is_authenticated) else None
    now = datetime.utcnow()

    try:
        row = DevicePushToken.query.filter_by(token=token).first()
        if row:
            if uid is not None:
                row.user_id = uid
            row.platform = platform or row.platform
            if app_version:
                row.app_version = app_version
            if device_info:
                row.device_info = device_info
            row.is_active = True
            row.last_seen_at = now
            row.updated_at = now
        else:
            row = DevicePushToken(
                user_id=uid,
                token=token,
                platform=platform or 'android',
                app_version=app_version,
                device_info=device_info,
                is_active=True,
                created_at=now,
                updated_at=now,
                last_seen_at=now,
            )
            db.session.add(row)
        db.session.commit()
        return jsonify({
            'status': 'ok',
            'registered': True,
            'bound_user': uid is not None,
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500


@user_bp.route('/api/fcm/unregister', methods=['POST'])
@csrf.exempt
def api_fcm_unregister():
    """Melepas tautan user_id dari FCM token saat logout (perangkat tetap bisa terima update aplikasi umum)."""
    from flask import jsonify
    from app.models.push_token import DevicePushToken

    data = request.get_json(silent=True) or request.form or {}
    token = str(data.get('token') or '').strip()
    if not token:
        return jsonify({'status': 'ok'})

    try:
        row = DevicePushToken.query.filter_by(token=token).first()
        if row:
            row.user_id = None
            db.session.commit()
        return jsonify({'status': 'ok'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500


@user_bp.route('/mitra/topup/<int:downline_id>', methods=['GET', 'POST'])
def upline_topup_downline(downline_id):
    """
    Halaman On-Demand Top-Up Mitra (Upline -> Downline).
    - Jika dibuka di browser tanpa login (misal klik link dari WhatsApp), tampilkan jembatan 1-klik
      untuk langsung membuka APK IPAY agar Upline tidak perlu login ulang di browser.
    - Jika sudah login (di dalam APK IPAY atau browser aktif), langsung tampilkan halaman top-up.
    """
    from app.models.user import User
    from app.services.balance_notification_service import (
        create_single_upline_dana_ticket,
        transfer_balance_to_downline,
    )

    if not current_user or not current_user.is_authenticated:
        ua = (request.headers.get('User-Agent') or '')
        if request.method == 'GET' and 'IPAY_NATIVE_APP' not in ua:
            target_path = f"/mitra/topup/{downline_id}"
            return render_template(
                'user/open_app_bridge.html',
                target_path=target_path,
                target_url=f"https://ipay.my.id{target_path}",
                deep_link=f"ipay://open?path={target_path}",
            )
        flash('Silakan masuk terlebih dahulu untuk mengakses halaman Isi Saldo Mitra.', 'info')
        return redirect(url_for('user.profil'))

    downline = User.query.get_or_404(downline_id)
    if downline.upline_id != current_user.id:
        flash('Akses ditolak. Akun ini bukan mitra/downline terdaftar Anda.', 'danger')
        return redirect(url_for('user.dashboard'))

    if request.method == 'POST':
        method = (request.form.get('method') or 'saldo').strip().lower()
        raw_nominal = (request.form.get('nominal') or '0').replace('.', '').replace(',', '').strip()
        try:
            nominal = int(float(raw_nominal))
        except Exception:
            nominal = 0

        if nominal < 10000:
            flash('Minimal pengisian saldo mitra adalah Rp 10.000.', 'warning')
            return redirect(url_for('user.upline_topup_downline', downline_id=downline.id))

        if method == 'dana_auto':
            ok, msg, trx = create_single_upline_dana_ticket(current_user, downline, nominal)
            if ok and trx:
                return redirect(url_for('trx.invoice', ref_id=trx.ref_id))
            flash(msg or 'Gagal membuat tiket DANA Otomatis.', 'danger')
            return redirect(url_for('user.upline_topup_downline', downline_id=downline.id))
        else:
            ok, msg, _ = transfer_balance_to_downline(current_user, downline, nominal)
            if ok:
                flash(f'✅ {msg}', 'success')
                return redirect(url_for('user.informasi'))
            flash(f'❌ {msg}', 'danger')
            return redirect(url_for('user.upline_topup_downline', downline_id=downline.id))

    return render_template(
        'user/upline_topup.html',
        downline=downline,
        upline=current_user,
    )







