"""
Skrip pengujian otomatis untuk Alur 2-Tahap Kategori E-Wallet & E-Money:
1. Hub Pemilihan Provider (/kategori/emoney)
2. Halaman Transaksi Khusus Provider (/kategori/emoney/<slug>)
3. Klasifikasi Provider Dinamis (DANA, GoPay vs GoPay Driver, OVO, e-Toll, dll.)
"""
import sys
import os
from types import SimpleNamespace

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from app import create_app
from app.routes.user import _classify_emoney_provider


def test_emoney_two_step_flow():
    app = create_app()
    client = app.test_client()

    print("\n" + "=" * 65)
    print("  VERIFIKASI ALUR 2-TAHAP E-WALLET & E-MONEY (HUB -> TRANSAKSI)")
    print("=" * 65)

    # 1. Uji Klasifikasi Provider Dinamis (termasuk GoPay vs GoPay Driver & Kartu e-Toll)
    print("\n[1/4] Menguji Klasifikasi Provider E-Wallet...")
    cases = [
        ("DANA", "DANA 20.000", "dana", True),
        ("GO PAY", "GoPay Customer 50.000", "gopay", True),
        ("GO PAY", "GoPay Driver 50.000", "gopay-driver", True),
        ("OVO", "OVO 25.000", "ovo", True),
        ("SHOPEE PAY", "ShopeePay 100.000", "shopeepay", True),
        ("LINKAJA", "LinkAja 50.000", "linkaja", True),
        ("GRAB", "Grab Customer 50.000", "grab", True),
        ("GRAB", "Grab Driver 50.000", "grab-driver", True),
        ("MAXIM", "Maxim 20.000", "maxim", False),
        ("MANDIRI E-TOLL", "Mandiri e-Toll 50.000", "mandiri-etoll", False),
        ("BRI BRIZZI", "BRI Brizzi 100.000", "brizzi", False),
        ("TAPCASH BNI", "TapCash BNI 50.000", "tapcash", False),
    ]
    for brand, name, expected_slug, expected_is_phone in cases:
        meta = _classify_emoney_provider(SimpleNamespace(brand=brand, name=name))
        assert meta['slug'] == expected_slug, f"Expected {expected_slug}, got {meta['slug']} for {brand}/{name}"
        assert meta['is_phone'] is expected_is_phone, f"Expected is_phone={expected_is_phone} for {brand}/{name}"
    print("  [OK] Klasifikasi 12 jenis provider (termasuk Driver & Kartu e-Toll) akurat 100%!")

    # 2. Uji Halaman Hub Pilihan Provider (/kategori/emoney)
    print("\n[2/4] Memeriksa Halaman Hub /kategori/emoney ...")
    res_hub = client.get('/kategori/emoney')
    assert res_hub.status_code == 200, f"Hub /kategori/emoney harus 200 OK, didapat {res_hub.status_code}"
    hub_html = res_hub.data.decode('utf-8')
    assert 'Pilih Provider E-Wallet' in hub_html
    assert 'ewSearchInput' in hub_html
    assert '/kategori/emoney/dana' in hub_html
    assert 'E-Wallet Bebas Nominal' not in hub_html, "Kartu E-Wallet Bebas Nominal tidak boleh tampil di hub"
    assert 'Aktivasi Perdana' not in hub_html
    print("  [OK] Halaman Hub /kategori/emoney bersih (Header + Search + Grid Provider)!")

    # 3. Uji Halaman Transaksi Khusus Provider (/kategori/emoney/dana)
    print("\n[3/4] Memeriksa Halaman Transaksi /kategori/emoney/dana ...")
    res_dana = client.get('/kategori/emoney/dana')
    assert res_dana.status_code == 200, f"/kategori/emoney/dana harus 200 OK, didapat {res_dana.status_code}"
    dana_html = res_dana.data.decode('utf-8')
    assert 'TOP UP DANA' in dana_html
    assert 'noHpInput' in dana_html
    assert 'pilihKontak()' in dana_html
    assert 'href="/kategori/emoney"' in dana_html
    assert 'data-provider="DANA"' in dana_html
    assert 'checkoutModal' in dana_html
    assert '/trx/checkout' in dana_html
    assert 'initialGuideState' not in dana_html, "Nominal provider terpilih harus langsung tampil tanpa layar kosong"
    print("  [OK] Halaman /kategori/emoney/dana menampilkan khusus produk DANA dengan kontak picker & modal checkout!")

    # 4. Uji Slug Tidak Valid -> Redirect Aman ke /kategori/emoney
    print("\n[4/4] Memeriksa Redirect Aman untuk Provider Tidak Valid...")
    res_invalid = client.get('/kategori/emoney/provider-tidak-ada', follow_redirects=False)
    assert res_invalid.status_code == 302
    assert res_invalid.headers['Location'].endswith('/kategori/emoney')
    print("  [OK] Provider tidak dikenal dialihkan dengan aman ke /kategori/emoney!")

    print("\n" + "=" * 65)
    print("  >>> VERIFIKASI E-WALLET 2-TAHAP LULUS 100% SEMPURNA! <<<")
    print("=" * 65 + "\n")


if __name__ == '__main__':
    test_emoney_two_step_flow()
