###############################################################################
#  SQLite Storage Layer — Avatar Management (avatars)
#
#  Uses Python standard library sqlite3 with zero external dependencies.
#  Admin operations have very low concurrency, so short-lived
#  "connect-execute-commit-close" connections are used to avoid sqlite3 cross-thread limits.
###############################################################################

import os
import sqlite3
from datetime import datetime

from utils.logger import logger

# Global database path set by init_db()
_db_path = None


def _now():
    return datetime.now().isoformat(timespec='seconds')


def init_db(db_path):
    """Initialize database and schema, and store global db_path."""
    global _db_path
    _db_path = db_path
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS avatars (
                avatar_id   TEXT PRIMARY KEY,
                name        TEXT DEFAULT '',
                description TEXT DEFAULT '',
                model_type  TEXT DEFAULT '',
                status      TEXT DEFAULT '',
                thumbnail   TEXT DEFAULT '',
                created_at  TEXT,
                updated_at  TEXT
            );
            CREATE TABLE IF NOT EXISTS avatar_actions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                avatar_id   TEXT NOT NULL,
                tag         TEXT NOT NULL,
                audiotype   INTEGER NOT NULL,
                description TEXT DEFAULT '',
                voice_text  TEXT DEFAULT '',
                imgpath     TEXT NOT NULL,
                audiopath   TEXT NOT NULL,
                created_at  TEXT,
                updated_at  TEXT,
                UNIQUE(avatar_id, tag),
                UNIQUE(avatar_id, audiotype)
            );
            CREATE TABLE IF NOT EXISTS products (
                code             TEXT PRIMARY KEY,
                name             TEXT NOT NULL,
                brand            TEXT DEFAULT '',
                price            INTEGER DEFAULT 0,
                price_display    TEXT DEFAULT '',
                description      TEXT DEFAULT '',
                base_script      TEXT DEFAULT '',
                action_audiotype INTEGER DEFAULT 4,
                sort_order       INTEGER DEFAULT 0,
                is_active        INTEGER DEFAULT 1,
                created_at       TEXT,
                updated_at       TEXT
            );
            """
        )
        # Lightweight migration for existing databases without voice_text column
        cols = {r[1] for r in conn.execute("PRAGMA table_info(avatar_actions)").fetchall()}
        if "voice_text" not in cols:
            conn.execute("ALTER TABLE avatar_actions ADD COLUMN voice_text TEXT DEFAULT ''")
        conn.commit()
    finally:
        conn.close()

    # Seed sample products once when the products table is empty
    try:
        seed_default_products(db_path)
    except Exception as e:
        logger.warning(f"Failed to seed default products: {e}")

    logger.info(f"admin db initialized: {db_path}")


def _connect(db_path=None):
    path = db_path or _db_path
    if not path:
        raise RuntimeError("admin db not initialized, call init_db() first")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


# ─── Avatar Management ─────────────────────────────────────────────────────

def list_avatars(db_path=None):
    """Return all avatar records ordered by creation time descending."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT avatar_id, name, description, model_type, status, thumbnail, "
            "created_at, updated_at FROM avatars ORDER BY created_at DESC, avatar_id ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def upsert_avatar(avatar_id, name=None, description=None, model_type=None,
                  status=None, db_path=None):
    """Insert or update avatar metadata. Omitted fields retain their existing values."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM avatars WHERE avatar_id=?", (avatar_id,)
        ).fetchone()
        now = _now()
        if row is None:
            conn.execute(
                "INSERT INTO avatars "
                "(avatar_id, name, description, model_type, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (avatar_id, name or '', description or '', model_type or '',
                 status or '', now, now),
            )
        else:
            conn.execute(
                "UPDATE avatars SET name=?, description=?, model_type=?, status=?, updated_at=? "
                "WHERE avatar_id=?",
                (
                    name if name is not None else row['name'],
                    description if description is not None else row['description'],
                    model_type if model_type is not None else row['model_type'],
                    status if status is not None else row['status'],
                    now,
                    avatar_id,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def update_avatar_status(avatar_id, status, db_path=None):
    """Update only the generation status of an existing avatar; returns whether a record was matched."""
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE avatars SET status=?, updated_at=? WHERE avatar_id=?",
            (status or '', _now(), avatar_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_avatar(avatar_id, db_path=None):
    """Delete avatar metadata and its custom actions; returns whether any avatar record was deleted."""
    conn = _connect(db_path)
    try:
        conn.execute("DELETE FROM avatar_actions WHERE avatar_id=?", (avatar_id,))
        cur = conn.execute("DELETE FROM avatars WHERE avatar_id=?", (avatar_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ─── Avatar Custom Actions ─────────────────────────────────────────────────

FIXED_ACTION_AUDIOTYPES = {
    "NOD": 2,
    "WAVE": 3,
    "WAVING": 3,
    "EXPLAIN": 4,
}


def list_avatar_actions(avatar_id, db_path=None):
    """Return all custom actions for an avatar ordered by audiotype ascending."""
    if not _db_path and not db_path:
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, avatar_id, tag, audiotype, description, voice_text, imgpath, audiopath, "
            "created_at, updated_at FROM avatar_actions WHERE avatar_id=? ORDER BY audiotype ASC",
            (avatar_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def upsert_avatar_action(avatar_id, tag, description, imgpath, audiopath,
                         voice_text="", audiotype=None, db_path=None):
    """Insert or update a custom action for an avatar and return the stored record."""
    norm_tag = tag.strip().upper()
    if norm_tag == "WAVING":
        norm_tag = "WAVE"
    conn = _connect(db_path)
    try:
        existing = conn.execute(
            "SELECT * FROM avatar_actions WHERE avatar_id=? AND tag=?",
            (avatar_id, norm_tag),
        ).fetchone()
        now = _now()
        if existing is not None:
            resolved_type = existing["audiotype"]
            conn.execute(
                "UPDATE avatar_actions SET description=?, voice_text=?, imgpath=?, audiopath=?, updated_at=? "
                "WHERE id=?",
                (description or "", voice_text or "", imgpath, audiopath, now, existing["id"]),
            )
        else:
            if audiotype is not None:
                resolved_type = int(audiotype)
            elif norm_tag in FIXED_ACTION_AUDIOTYPES:
                resolved_type = FIXED_ACTION_AUDIOTYPES[norm_tag]
            else:
                row = conn.execute(
                    "SELECT MAX(audiotype) AS max_type FROM avatar_actions WHERE avatar_id=?",
                    (avatar_id,),
                ).fetchone()
                max_type = row["max_type"] if row and row["max_type"] is not None else 4
                resolved_type = max(4, int(max_type)) + 1

            conn.execute(
                "INSERT INTO avatar_actions "
                "(avatar_id, tag, audiotype, description, voice_text, imgpath, audiopath, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (avatar_id, norm_tag, resolved_type, description or "", voice_text or "", imgpath, audiopath, now, now),
            )
        conn.commit()
        row = conn.execute(
            "SELECT id, avatar_id, tag, audiotype, description, voice_text, imgpath, audiopath, "
            "created_at, updated_at FROM avatar_actions WHERE avatar_id=? AND tag=?",
            (avatar_id, norm_tag),
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def delete_avatar_action(avatar_id, tag, db_path=None):
    """Delete a custom action by avatar_id and tag; returns the deleted record or None."""
    norm_tag = tag.strip().upper()
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, avatar_id, tag, audiotype, description, voice_text, imgpath, audiopath, "
            "created_at, updated_at FROM avatar_actions WHERE avatar_id=? AND tag=?",
            (avatar_id, norm_tag),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM avatar_actions WHERE id=?", (row["id"],))
        conn.commit()
        return dict(row)
    finally:
        conn.close()


# ─── Product Store (Commercial Livestream Catalog) ─────────────────────────

def _format_vnd(price: int) -> str:
    if not price or price <= 0:
        return ""
    return f"{int(price):,}".replace(",", ".") + "đ"


def _build_default_script(code: str, name: str, brand: str, price_display: str, description: str) -> str:
    parts = [f"Mã {code} là {name}"]
    if brand:
        parts.append(f"của nhãn hàng {brand}")
    if description:
        parts.append(description.rstrip("."))
    if price_display:
        parts.append(f"giá ưu đãi hôm nay chỉ {price_display}")
    body = ", ".join(parts) + "."
    return f"{body} Anh chị ưng mẫu này bình luận ngay mã {code} để shop giữ hàng nhé!"


def _row_to_product(row) -> dict:
    d = dict(row)
    d["is_active"] = bool(d.get("is_active", 1))
    return d


def is_db_initialized() -> bool:
    return bool(_db_path)


def seed_default_products(db_path=None):
    """Populate default sample products when the products table is completely empty."""
    conn = _connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        if count > 0:
            return 0
    finally:
        conn.close()

    from products import SAMPLE_PRODUCTS
    inserted = bulk_upsert_products(SAMPLE_PRODUCTS, replace_all=False, db_path=db_path)
    logger.info(f"Seeded {len(inserted)} sample products into admin db")
    return len(inserted)


def list_products(active_only: bool = True, db_path=None) -> list[dict]:
    """Return stored products ordered by sort_order ASC, code ASC."""
    if not _db_path and not db_path:
        return []
    conn = _connect(db_path)
    try:
        sql = (
            "SELECT code, name, brand, price, price_display, description, base_script, "
            "action_audiotype, sort_order, is_active, created_at, updated_at FROM products "
        )
        if active_only:
            sql += "WHERE is_active=1 "
        sql += "ORDER BY sort_order ASC, code ASC"
        rows = conn.execute(sql).fetchall()
        return [_row_to_product(r) for r in rows]
    finally:
        conn.close()


def get_product(code: str, db_path=None):
    """Return a single product by code or None."""
    if not _db_path and not db_path:
        return None
    target = str(code or "").strip()
    if not target:
        return None
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT code, name, brand, price, price_display, description, base_script, "
            "action_audiotype, sort_order, is_active, created_at, updated_at "
            "FROM products WHERE code=?",
            (target,),
        ).fetchone()
        return _row_to_product(row) if row else None
    finally:
        conn.close()


def _next_product_code(conn) -> str:
    rows = conn.execute("SELECT code FROM products").fetchall()
    max_num = 0
    for r in rows:
        c = str(r["code"]).strip()
        if c.isdigit():
            max_num = max(max_num, int(c))
    return str(max_num + 1).zfill(3)


def upsert_product(item: dict, db_path=None) -> dict:
    """Insert or update a product record and return the stored dictionary."""
    if not isinstance(item, dict):
        raise ValueError("Product payload must be a JSON object")

    conn = _connect(db_path)
    try:
        raw_code = str(item.get("code") or "").strip()
        code = raw_code if raw_code else _next_product_code(conn)
        existing = conn.execute("SELECT * FROM products WHERE code=?", (code,)).fetchone()

        name = str(item.get("name") if item.get("name") is not None else (existing["name"] if existing else "")).strip()
        if not name:
            raise ValueError(f"Product name is required (code={code})")

        brand = str(item.get("brand") if item.get("brand") is not None else (existing["brand"] if existing else "")).strip()
        raw_price = item.get("price")
        if raw_price is None or raw_price == "":
            price = int(existing["price"]) if existing else 0
        else:
            price = int(float(str(raw_price).replace(".", "").replace(",", "").replace("đ", "").replace("VND", "").strip()))

        raw_pd = item.get("price_display")
        if raw_pd is not None and str(raw_pd).strip():
            price_display = str(raw_pd).strip()
        elif price > 0:
            price_display = _format_vnd(price)
        elif existing:
            price_display = existing["price_display"]
        else:
            price_display = ""

        description = str(
            item.get("description") if item.get("description") is not None else (existing["description"] if existing else "")
        ).strip()

        raw_script = item.get("base_script")
        if raw_script is not None and str(raw_script).strip():
            base_script = str(raw_script).strip()
        elif existing and raw_script is None and existing["base_script"]:
            base_script = existing["base_script"]
        else:
            base_script = _build_default_script(code, name, brand, price_display, description)

        action_audiotype = int(
            item.get("action_audiotype")
            if item.get("action_audiotype") is not None
            else (existing["action_audiotype"] if existing else 4)
        )
        if item.get("sort_order") is not None:
            sort_order = int(item["sort_order"])
        elif existing is not None:
            sort_order = int(existing["sort_order"])
        else:
            max_sort = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM products").fetchone()[0]
            sort_order = int(max_sort) + 1

        if "is_active" in item and item["is_active"] is not None:
            is_active = 1 if bool(item["is_active"]) else 0
        elif existing is not None:
            is_active = int(existing["is_active"])
        else:
            is_active = 1

        now = _now()
        if existing is None:
            conn.execute(
                "INSERT INTO products "
                "(code, name, brand, price, price_display, description, base_script, "
                "action_audiotype, sort_order, is_active, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (code, name, brand, price, price_display, description, base_script,
                 action_audiotype, sort_order, is_active, now, now),
            )
        else:
            conn.execute(
                "UPDATE products SET name=?, brand=?, price=?, price_display=?, description=?, "
                "base_script=?, action_audiotype=?, sort_order=?, is_active=?, updated_at=? "
                "WHERE code=?",
                (name, brand, price, price_display, description, base_script,
                 action_audiotype, sort_order, is_active, now, code),
            )
        conn.commit()
        row = conn.execute(
            "SELECT code, name, brand, price, price_display, description, base_script, "
            "action_audiotype, sort_order, is_active, created_at, updated_at "
            "FROM products WHERE code=?",
            (code,),
        ).fetchone()
        return _row_to_product(row)
    finally:
        conn.close()


def bulk_upsert_products(items: list[dict], replace_all: bool = False, db_path=None) -> list[dict]:
    """Insert or update multiple products; optionally clear existing catalog first."""
    if replace_all:
        conn = _connect(db_path)
        try:
            conn.execute("DELETE FROM products")
            conn.commit()
        finally:
            conn.close()
    saved = []
    for item in items:
        saved.append(upsert_product(item, db_path=db_path))
    return saved


def delete_product(code: str, db_path=None):
    """Delete a product by code; returns the deleted record or None."""
    target = str(code or "").strip()
    if not target:
        return None
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT code, name, brand, price, price_display, description, base_script, "
            "action_audiotype, sort_order, is_active, created_at, updated_at "
            "FROM products WHERE code=?",
            (target,),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM products WHERE code=?", (target,))
        conn.commit()
        return _row_to_product(row)
    finally:
        conn.close()
