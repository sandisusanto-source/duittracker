"""
Kerangka integrasi API otomatis (TikTok Shop, TikTok Ads, Accurate Online).

Tujuan modul ini: SEMUA bagian non-API sudah jadi & teruji —
  * penyimpanan kredensial (lewat menu Pengaturan atau environment variable)
  * pengecekan kelengkapan kredensial & jangkauan jaringan
  * penjadwalan + pencatatan hasil sinkronisasi (sync_log)
  * helper penulisan ke tabel (sales_daily, ad_spend_product_daily, products)

Yang BELUM ada: pemanggilan endpoint HTTP tiap penyedia — itu baru bisa
ditulis & diuji setelah kredensial resmi terbit (perlu approval TikTok /
Accurate). Begitu kredensial masuk, cukup isi fungsi `_fetch_*` di bawah;
seluruh plumbing di sekitarnya tidak perlu diubah.

Aturan kredensial: environment variable SELALU menang atas nilai di
database (lebih aman & tahan restart). Contoh nama env:
    TIKTOK_SHOP_APP_KEY, TIKTOK_ADS_ACCESS_TOKEN, ACCURATE_CLIENT_ID
"""

import os
import socket
import ssl
from datetime import datetime, timedelta

from db import execute, get_conn, query, query_one

# ──────────────────────────────────────────────────────────────
# Spesifikasi penyedia
# ──────────────────────────────────────────────────────────────
PROVIDERS = {
    "tiktok_shop": {
        "label": "TikTok Shop — Pesanan & Omzet",
        "help": "Daftar app di TikTok Shop Partner Center, lalu otorisasi toko Anda.",
        "host": "open-api.tiktokglobalshop.com",
        "fields": [
            {"key": "app_key", "label": "App Key", "secret": False},
            {"key": "app_secret", "label": "App Secret", "secret": True},
            {"key": "shop_cipher", "label": "Shop Cipher", "secret": False},
            {"key": "access_token", "label": "Access Token", "secret": True},
            {"key": "refresh_token", "label": "Refresh Token", "secret": True},
        ],
        "required": ["app_key", "app_secret", "access_token"],
        "fills": "Pesanan per SKU → omzet, qty, jumlah order",
    },
    "tiktok_ads": {
        "label": "TikTok Ads — Biaya Iklan per Produk",
        "help": "Daftar app di TikTok for Business, lalu otorisasi akun advertiser.",
        "host": "business-api.tiktok.com",
        "fields": [
            {"key": "app_id", "label": "App ID", "secret": False},
            {"key": "secret", "label": "Secret", "secret": True},
            {"key": "advertiser_id", "label": "Advertiser ID", "secret": False},
            {"key": "access_token", "label": "Access Token", "secret": True},
        ],
        "required": ["app_id", "secret", "advertiser_id", "access_token"],
        "fills": "Biaya iklan per SKU → laba bersih & laba per unit",
    },
    "accurate": {
        "label": "Accurate Online — HPP & Stok",
        "help": "Buat aplikasi di portal developer Accurate, lalu otorisasi database Anda.",
        "host": "public.accurate.id",
        "fields": [
            {"key": "client_id", "label": "Client ID", "secret": False},
            {"key": "client_secret", "label": "Client Secret", "secret": True},
            {"key": "access_token", "label": "Access Token", "secret": True},
            {"key": "database_id", "label": "Database ID", "secret": False},
        ],
        "required": ["client_id", "client_secret", "access_token"],
        "fills": "HPP rata-rata & stok per SKU",
    },
}


class NotConfigured(Exception):
    """Kredensial belum lengkap."""


class NotImplementedYet(Exception):
    """Plumbing siap, endpoint HTTP belum ditulis (menunggu kredensial resmi)."""


# ──────────────────────────────────────────────────────────────
# Kredensial
# ──────────────────────────────────────────────────────────────
def env_name(provider, key):
    return (provider + "_" + key).upper()


def get_cred(provider, key):
    """Env var menang; kalau kosong baru ambil dari database."""
    val = os.environ.get(env_name(provider, key))
    if val:
        return val.strip()
    row = query_one(
        "SELECT value FROM api_credentials WHERE provider=? AND key=?", (provider, key)
    )
    return (row["value"].strip() if row and row["value"] else None)


def cred_source(provider, key):
    if os.environ.get(env_name(provider, key)):
        return "env"
    row = query_one(
        "SELECT value FROM api_credentials WHERE provider=? AND key=?", (provider, key)
    )
    return "db" if (row and row["value"]) else None


def set_cred(provider, key, value):
    now = datetime.now().isoformat(timespec="seconds")
    if value is None or str(value).strip() == "":
        execute("DELETE FROM api_credentials WHERE provider=? AND key=?", (provider, key))
        return
    execute(
        """INSERT INTO api_credentials (provider, key, value, updated_at)
           VALUES (?,?,?,?)
           ON CONFLICT(provider, key) DO UPDATE SET
             value=excluded.value, updated_at=excluded.updated_at""",
        (provider, key, str(value).strip(), now),
    )


def missing_fields(provider):
    spec = PROVIDERS[provider]
    return [k for k in spec["required"] if not get_cred(provider, k)]


def is_configured(provider):
    return not missing_fields(provider)


def _mask(value):
    if not value:
        return None
    v = str(value)
    return ("•" * max(len(v) - 4, 4)) + v[-4:] if len(v) > 4 else "••••"


def status():
    """Ringkasan untuk menu Pengaturan — nilai rahasia selalu dimask."""
    out = []
    for pid, spec in PROVIDERS.items():
        fields = []
        for f in spec["fields"]:
            val = get_cred(pid, f["key"])
            fields.append({
                "key": f["key"],
                "label": f["label"],
                "secret": f["secret"],
                "filled": bool(val),
                "preview": _mask(val) if f["secret"] else (val or None),
                "source": cred_source(pid, f["key"]),
                "env_name": env_name(pid, f["key"]),
                "required": f["key"] in spec["required"],
            })
        last = query_one(
            "SELECT * FROM sync_log WHERE provider=? ORDER BY id DESC LIMIT 1", (pid,)
        )
        out.append({
            "id": pid,
            "label": spec["label"],
            "help": spec["help"],
            "fills": spec["fills"],
            "host": spec["host"],
            "configured": is_configured(pid),
            "missing": missing_fields(pid),
            "fields": fields,
            "last_sync": last,
        })
    return out


# ──────────────────────────────────────────────────────────────
# Tes koneksi
# ──────────────────────────────────────────────────────────────
def _reachable(host, timeout=8):
    """Cek apakah host API bisa dijangkau dari server ini (TLS handshake)."""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return True, "Jaringan ke %s OK." % host
    except Exception as e:
        return False, "Tidak bisa menjangkau %s (%s)." % (host, type(e).__name__)


def test_connection(provider):
    """Cek kelengkapan kredensial + jangkauan jaringan. Tidak memanggil endpoint."""
    spec = PROVIDERS[provider]
    miss = missing_fields(provider)
    net_ok, net_msg = _reachable(spec["host"])
    if miss:
        return {
            "ok": False,
            "stage": "kredensial",
            "message": "Kredensial belum lengkap: " + ", ".join(miss) + ". " + net_msg,
            "network_ok": net_ok,
        }
    return {
        "ok": net_ok,
        "stage": "jaringan" if not net_ok else "siap",
        "message": net_msg + (
            " Kredensial lengkap — endpoint penarikan data belum diaktifkan."
            if net_ok else " Kredensial lengkap, tapi jaringan server memblokir host ini."
        ),
        "network_ok": net_ok,
    }


# ──────────────────────────────────────────────────────────────
# Helper penulisan data (dipakai oleh implementasi API nanti)
# ──────────────────────────────────────────────────────────────
def save_sales_rows(rows):
    """rows: dict(date, channel, sku, qty, revenue, order_count)."""
    n = 0
    with get_conn() as conn:
        for r in rows:
            conn.execute(
                """INSERT INTO sales_daily (date, channel, sku, qty, revenue, order_count)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(date, channel, sku) DO UPDATE SET
                     qty=excluded.qty, revenue=excluded.revenue,
                     order_count=excluded.order_count""",
                (r["date"], r["channel"], r.get("sku"), int(r.get("qty", 0)),
                 float(r.get("revenue", 0)), int(r.get("order_count", 0))),
            )
            n += 1
    return n


def save_ad_product_rows(rows):
    """rows: dict(date, channel, sku, cost, [impressions, clicks, conversions, revenue_attributed])."""
    n = 0
    with get_conn() as conn:
        for r in rows:
            conn.execute(
                """INSERT INTO ad_spend_product_daily
                   (date, channel, sku, cost, impressions, clicks, conversions, revenue_attributed)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(date, channel, sku) DO UPDATE SET
                     cost=excluded.cost, impressions=excluded.impressions,
                     clicks=excluded.clicks, conversions=excluded.conversions,
                     revenue_attributed=excluded.revenue_attributed""",
                (r["date"], r["channel"], r["sku"], float(r.get("cost", 0)),
                 int(r.get("impressions", 0)), int(r.get("clicks", 0)),
                 int(r.get("conversions", 0)), float(r.get("revenue_attributed", 0))),
            )
            n += 1
    return n


def save_cost_prices(mapping):
    """mapping: {sku: hpp}. Tidak menimpa nama produk yang sudah ada."""
    n = 0
    with get_conn() as conn:
        for sku, hpp in mapping.items():
            conn.execute(
                """INSERT INTO products (sku, name, cost_price) VALUES (?,?,?)
                   ON CONFLICT(sku) DO UPDATE SET cost_price=excluded.cost_price""",
                (sku, sku, float(hpp or 0)),
            )
            n += 1
    return n


# ──────────────────────────────────────────────────────────────
# Penarikan data per penyedia (diisi saat kredensial resmi terbit)
# ──────────────────────────────────────────────────────────────
def _fetch_tiktok_shop(date_from, date_to):
    raise NotImplementedYet(
        "Endpoint TikTok Shop Open API belum diaktifkan — menunggu app_key/secret "
        "resmi & approval TikTok. Sementara pakai upload file export."
    )


def _fetch_tiktok_ads(date_from, date_to):
    raise NotImplementedYet(
        "Endpoint TikTok Ads API (laporan per produk) belum diaktifkan — menunggu "
        "advertiser_id & access_token resmi. Sementara pakai upload file export."
    )


def _fetch_accurate(date_from, date_to):
    raise NotImplementedYet(
        "Endpoint Accurate Online belum diaktifkan — menunggu client_id/secret resmi. "
        "Sementara pakai upload file 'Kuantitas Barang per Gudang'."
    )


FETCHERS = {
    "tiktok_shop": _fetch_tiktok_shop,
    "tiktok_ads": _fetch_tiktok_ads,
    "accurate": _fetch_accurate,
}


# ──────────────────────────────────────────────────────────────
# Sinkronisasi
# ──────────────────────────────────────────────────────────────
def sync(provider, days=7):
    """Tarik data provider untuk N hari terakhir. Selalu tercatat di sync_log."""
    if provider not in PROVIDERS:
        return {"provider": provider, "status": "error", "message": "Provider tak dikenal."}

    started = datetime.now()
    date_to = started.strftime("%Y-%m-%d")
    date_from = (started - timedelta(days=days)).strftime("%Y-%m-%d")

    status_, message, rows = "ok", "", 0
    try:
        if not is_configured(provider):
            raise NotConfigured(
                "Kredensial belum lengkap: " + ", ".join(missing_fields(provider))
            )
        rows = FETCHERS[provider](date_from, date_to) or 0
        message = "Berhasil menarik %d baris (%s s/d %s)." % (rows, date_from, date_to)
    except NotConfigured as e:
        status_, message = "skipped", str(e)
    except NotImplementedYet as e:
        status_, message = "skipped", str(e)
    except Exception as e:
        status_, message = "error", "%s: %s" % (type(e).__name__, e)

    execute(
        """INSERT INTO sync_log (provider, started_at, finished_at, status, message, rows)
           VALUES (?,?,?,?,?,?)""",
        (provider, started.isoformat(timespec="seconds"),
         datetime.now().isoformat(timespec="seconds"), status_, message, rows),
    )
    return {"provider": provider, "status": status_, "message": message, "rows": rows}


def sync_all(days=7):
    return [sync(p, days) for p in PROVIDERS]


def recent_logs(limit=20):
    return query("SELECT * FROM sync_log ORDER BY id DESC LIMIT ?", (limit,))
