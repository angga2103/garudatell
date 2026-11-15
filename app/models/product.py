from datetime import datetime
from app.extensions import db

class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sku_code = db.Column(db.String(50), unique=True, nullable=False)
    name = db.Column(db.String(150), nullable=False)
    category = db.Column(db.String(50), nullable=False, index=True)
    brand = db.Column(db.String(50), nullable=False, index=True)
    base_price = db.Column(db.Float, nullable=False)
    sell_price = db.Column(db.Float, nullable=False)
    is_active = db.Column(db.Boolean, default=True, index=True)
    
    # Kolom baru pendeteksi edit manual
    is_manual_margin = db.Column(db.Boolean, default=False)

    # Kolom deskripsi produk (dari Digiflazz atau edit manual admin)
    description = db.Column(db.Text, nullable=True)
    is_manual_desc = db.Column(db.Boolean, default=False)

    # Nama Seller Digiflazz (dari endpoint /v1/price-list)
    seller_name = db.Column(db.String(100), nullable=True, index=True)

    # Gembok Admin: jika True, Auto-Sync Digiflazz dilarang mengaktifkan kembali produk ini
    is_admin_disabled = db.Column(db.Boolean, default=False, nullable=True, index=True)

    # Kolom Pelacak Sinkronisasi Provider & Status Riil (Pemisahan Status)
    last_sync_status = db.Column(db.String(20), default='NORMAL', nullable=True, index=True)
    last_sync_at = db.Column(db.DateTime, nullable=True)
    status_reason = db.Column(db.String(255), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=True)

    __table_args__ = (
        db.Index('idx_product_category_active', 'category', 'is_active'),
        db.Index('idx_product_brand_active', 'brand', 'is_active'),
        db.Index('idx_product_cat_brand_active', 'category', 'brand', 'is_active'),
    )

    @property
    def provider_status(self):
        """Status produk murni dari upstream Digiflazz (NORMAL, CUTOFF_SELLER, CUTOFF_BUYER, OMITTED)."""
        return self.last_sync_status or ('NORMAL' if self.is_active or self.is_admin_disabled else 'CUTOFF')

    @property
    def admin_status(self):
        """Status kontrol gembok manual admin (LOCKED / UNLOCKED)."""
        return 'LOCKED' if bool(self.is_admin_disabled) else 'UNLOCKED'

    @property
    def availability_status(self):
        """Status akhir efektif untuk ditampilkan ke pengguna & penjualan (ACTIVE, LOCKED, CUTOFF)."""
        if bool(self.is_admin_disabled):
            return 'LOCKED'
        return 'ACTIVE' if bool(self.is_active) else 'CUTOFF'


class ProductStatusLog(db.Model):
    """
    Tabel Audit Trail Status Produk:
    Mencatat setiap transisi status produk secara historis & permanen.
    """
    __tablename__ = 'product_status_logs'
    id = db.Column(db.Integer, primary_key=True)
    sku_code = db.Column(db.String(50), nullable=False, index=True)
    old_status = db.Column(db.String(30), nullable=True)
    new_status = db.Column(db.String(30), nullable=False)
    source = db.Column(db.String(50), nullable=False)  # 'DIGIFLAZZ_SYNC', 'ADMIN', 'SYSTEM_DISRUPTION', 'RECONCILIATION'
    reason = db.Column(db.Text, nullable=True)
    rc = db.Column(db.String(10), nullable=True)
    changed_by = db.Column(db.String(100), default='system')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


def record_product_status_change(sku_code, old_status, new_status, source, reason=None, rc=None, changed_by='system'):
    """Fungsi pembantu mandiri untuk mencatat riwayat perubahan status produk ke ProductStatusLog."""
    if not sku_code:
        return
    try:
        log = ProductStatusLog(
            sku_code=sku_code,
            old_status=str(old_status) if old_status is not None else None,
            new_status=str(new_status),
            source=source,
            reason=str(reason) if reason else None,
            rc=str(rc) if rc else None,
            changed_by=str(changed_by) if changed_by else 'system',
            created_at=datetime.utcnow()
        )
        db.session.add(log)
    except Exception as e:
        print(f"[AUDIT TRAIL ERROR] Gagal mencatat riwayat status {sku_code}: {e}")
