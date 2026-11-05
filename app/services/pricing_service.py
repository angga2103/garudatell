# ==============================================================================
# PRICING SERVICE - MESIN PENETAPAN HARGA OTOMATIS & MARGIN CERDAS
# ==============================================================================
# Mendukung 2 Mode Strategi Penentuan Harga (Dapat Dipilih Melalui Panel Admin):
# Mode 1: 'tier_5_level' (Default) -> Murni 5 Level Dinamis (Sesuai Pengaturan Admin)
#         untuk SEMUA produk (PLN, Pulsa, Data, E-Wallet, Game, dll).
# Mode 2: 'smart_category' -> Direct Net-Pricing Khusus Kategori (Play Store Ready).
#
# Dilengkapi:
# 1. Safety Floor Pascabayar (Min Admin Rp 3.500) agar tidak defisit MDR QRIS 0.7%.
# 2. Safety Guard Anti-Rugi untuk Produk Kunci Manual (Anti-Jebakan Modal Naik).
# ==============================================================================

import logging
from app.models.margin import MarginTier

logger = logging.getLogger(__name__)

# Margin Fallback Default jika tidak terdefinisi di database
DEFAULT_TIER_RULES = [
    {'level': 1, 'min_price': 0.0, 'max_price': 12000.0, 'margin': 500.0},
    {'level': 2, 'min_price': 12001.0, 'max_price': 50000.0, 'margin': 800.0},
    {'level': 3, 'min_price': 50001.0, 'max_price': 100000.0, 'margin': 1200.0},
    {'level': 4, 'min_price': 100001.0, 'max_price': 500000.0, 'margin': 2000.0},
    {'level': 5, 'min_price': 500001.0, 'max_price': 99999999.0, 'margin': 4000.0},
]


def get_tier_margin(base, tiers=None):
    """
    Mengambil margin keuntungan berdasarkan rentang harga modal dari tabel MarginTier.
    Jika tiers tidak diberikan, query dari database atau gunakan DEFAULT_TIER_RULES.
    """
    t_list = tiers
    if t_list is None:
        try:
            t_list = MarginTier.query.order_by(MarginTier.level).all()
        except Exception:
            t_list = None

    if t_list:
        sorted_tiers = sorted(
            t_list,
            key=lambda x: getattr(x, 'level', 0) if hasattr(x, 'level') else (x.get('level', 0) if isinstance(x, dict) else 0)
        )
        for t in sorted_tiers:
            t_min = float(getattr(t, 'min_price', 0.0) if hasattr(t, 'min_price') else (t.get('min_price', 0.0) if isinstance(t, dict) else 0.0) or 0.0)
            t_max = float(getattr(t, 'max_price', 99999999.0) if hasattr(t, 'max_price') else (t.get('max_price', 99999999.0) if isinstance(t, dict) else 99999999.0) or 99999999.0)
            t_margin = float(getattr(t, 'margin', 0.0) if hasattr(t, 'margin') else (t.get('margin', 0.0) if isinstance(t, dict) else 0.0) or 0.0)
            if t_min <= base <= t_max or base <= t_max or (base >= t_min and t_max >= 99000000.0):
                return t_margin

        last_t = sorted_tiers[-1]
        return float(getattr(last_t, 'margin', 0.0) if hasattr(last_t, 'margin') else (last_t.get('margin', 0.0) if isinstance(last_t, dict) else 0.0) or 0.0)

    # Fallback default jika tabel MarginTier kosong
    for dt in DEFAULT_TIER_RULES:
        if base <= dt['max_price']:
            return dt['margin']
    return DEFAULT_TIER_RULES[-1]['margin']


def calculate_smart_price(product_or_dict, tiers=None, pricing_mode=None):
    """
    Menghitung harga jual cerdas dan optimal untuk iPay.my.id.

    Mendukung 2 Mode Strategi (pricing_mode):
    - 'tier_5_level': (DEFAULT) Murni menggunakan Rumus 1 (5 Level Auto-Tier Dinamis)
      untuk SEMUA produk (Token PLN, Pulsa, Data, E-Money, Game, dll).
      Pascabayar tetap diproteksi dengan Safety Floor Min Admin Rp 3.500 agar tidak rugi QRIS MDR.

    - 'smart_category': Menggunakan Rumus 2 (Direct Net-Pricing / Play Store Ready)
      dengan margin tipis spesifik per kategori:
      1. Pascabayar: Margin Rp 1.500, Min Admin Rp 3.500
      2. Token PLN Prabayar: Margin Flat Rp 250 (daya saing maksimal konter)
      3. Pulsa Reguler: Margin Rp 250 / 450 / 750
      4. Paket Data: Margin Rp 600 / 1.000 / 1.500
      5. E-Wallet: Margin Rp 400 / 700 / 1.200
      6. Games: Margin Rp 500 / 1.000 / 2.000
      7. Default Fallback: Mengikuti 5 Level Auto-Tier Umum
    """
    if pricing_mode is None:
        try:
            from app.services.setting_service import get_setting_value
            pricing_mode = get_setting_value('pricing_mode', 'tier_5_level')
        except Exception:
            pricing_mode = 'tier_5_level'

    if hasattr(product_or_dict, 'base_price'):
        base = float(product_or_dict.base_price or 0.0)
        category = str(product_or_dict.category or '')
        brand = str(product_or_dict.brand or '')
        name = str(product_or_dict.name or '')
        sku = str(product_or_dict.sku_code or '')
    elif isinstance(product_or_dict, dict):
        base = float(product_or_dict.get('base_price') or product_or_dict.get('price') or 0.0)
        category = str(product_or_dict.get('category') or '')
        brand = str(product_or_dict.get('brand') or '')
        name = str(product_or_dict.get('name') or product_or_dict.get('product_name') or '')
        sku = str(product_or_dict.get('sku_code') or product_or_dict.get('code') or '')
    else:
        base = float(product_or_dict or 0.0)
        category, brand, name, sku = '', '', '', ''

    if base <= 0:
        return 0.0

    cat_l = category.lower().strip()
    brand_l = brand.lower().strip()
    name_l = name.lower().strip()
    sku_l = sku.lower().strip()

    is_pasca = ('pascabayar' in cat_l or 'tagihan' in cat_l or sku_l.startswith('post') or
                'pdam' in brand_l or 'bpjs' in brand_l or 'multifinance' in brand_l)

    # --------------------------------------------------------------------------
    # MODE 1: 5 LEVEL DINAMIS (PENGATURAN ADMIN - AKTIF SAAT INI)
    # --------------------------------------------------------------------------
    if pricing_mode == 'tier_5_level':
        margin = get_tier_margin(base, tiers)
        if is_pasca:
            # Pascabayar: base_price adalah fee provider. Proteksi min fee admin Rp 3.500
            return round(max(3500.0, base + margin), 2)
        # Seluruh produk (PLN, Pulsa, Data, E-Wallet, Game) murni mengikuti tier margin!
        return round(base + margin, 2)

    # --------------------------------------------------------------------------
    # MODE 2: RUMUS KHUSUS KATEGORI (PLAY STORE READY / DIRECT NET-PRICING)
    # --------------------------------------------------------------------------
    if is_pasca:
        return round(max(3500.0, base + 1500.0), 2)

    # Token PLN Prabayar -> Flat +Rp 250
    if ('pln' in cat_l or 'pln' in brand_l or ('token' in name_l and 'pln' in name_l)):
        return round(base + 250.0, 2)

    # Pulsa Reguler -> +250 / +450 / +750
    if ('pulsa' in cat_l and 'data' not in cat_l and 'kuota' not in cat_l and 'paket' not in cat_l):
        if base <= 12000.0:
            return round(base + 250.0, 2)
        elif base <= 50000.0:
            return round(base + 450.0, 2)
        else:
            return round(base + 750.0, 2)

    # Paket Data -> +600 / +1.000 / +1.500
    if ('data' in cat_l or 'kuota' in cat_l or 'internet' in cat_l or
            'data' in name_l or 'kuota' in name_l or 'paket internet' in name_l):
        if base <= 25000.0:
            return round(base + 600.0, 2)
        elif base <= 75000.0:
            return round(base + 1000.0, 2)
        else:
            return round(base + 1500.0, 2)

    # E-Wallet / E-Money -> +400 / +700 / +1.200
    if ('emoney' in cat_l or 'e-money' in cat_l or 'wallet' in cat_l or
            any(w in brand_l for w in ['dana', 'gopay', 'ovo', 'shopeepay', 'linkaja', 'kaspro'])):
        if base <= 25000.0:
            return round(base + 400.0, 2)
        elif base <= 100000.0:
            return round(base + 700.0, 2)
        else:
            return round(base + 1200.0, 2)

    # Games & Voucher -> +500 / +1.000 / +2.000
    if ('game' in cat_l or 'voucher' in cat_l or
            any(w in brand_l for w in ['free fire', 'mobile legends', 'mlbb', 'pubg', 'genshin', 'roblox', 'valorant', 'honkai'])):
        if base <= 25000.0:
            return round(base + 500.0, 2)
        elif base <= 100000.0:
            return round(base + 1000.0, 2)
        else:
            return round(base + 2000.0, 2)

    # Fallback Auto-Tier Umum untuk kategori lainnya
    margin = get_tier_margin(base, tiers)
    return round(base + margin, 2)


def enforce_manual_price_safety_guard(product, new_base_price):
    """
    SAFETY GUARD ANTI-RUGI UNTUK PRODUK KUNCI MANUAL:
    Memeriksa apakah kenaikan harga modal baru dari provider melampaui harga jual manual.
    Jika modal > harga jual:
    - Otomatis menaikkan harga jual menjadi (modal baru + Rp 100) sebagai Safety Floor.
    - Mengembalikan True dan pesan peringatan untuk dikirim ke bot / log.
    Jika modal <= harga jual:
    - Mempertahankan harga jual manual apa adanya (Aman).
    """
    if not product or not getattr(product, 'is_manual_margin', False):
        return False, None

    new_base = float(new_base_price or 0.0)
    current_sell = float(product.sell_price or 0.0)

    if new_base > current_sell:
        old_sell = current_sell
        safety_sell = round(new_base + 100.0, 2)
        product.sell_price = safety_sell
        msg = (
            f"⚠️ [SAFETY GUARD ALERT] SKU '{product.sku_code}' ({product.name}) terkunci manual di Rp {old_sell:,.0f}, "
            f"namun harga modal Digiflazz naik menjadi Rp {new_base:,.0f}! "
            f"Sistem otomatis menaikkan harga jual ke Safety Floor Rp {safety_sell:,.0f} demi mencegah transaksi rugi."
        )
        logger.warning(msg)
        return True, msg

    return False, None
