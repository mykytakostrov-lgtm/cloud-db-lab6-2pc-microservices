# warehouse_service.py - Мікросервіс "Склад" (Порт 8081, Учасник 2PC + API Рівня 1)
import os
import time
import pymysql
from flask import Flask, request, jsonify

app = Flask(__name__)


def get_db(use_db=True):
    kwargs = dict(
        host=os.environ["RDS_HOST"],
        user=os.environ["RDS_USER"],
        password=os.environ["RDS_PASS"],
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )
    if use_db:
        kwargs["database"] = "warehouse"
    return pymysql.connect(**kwargs)


def wait_for_db():
    for attempt in range(30):
        try:
            conn = get_db(use_db=False)
            with conn.cursor() as cur:
                cur.execute(
                    "CREATE DATABASE IF NOT EXISTS warehouse "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            conn.commit()
            conn.close()
            return
        except Exception as exc:
            print(f"[WAREHOUSE] Очікування RDS ({attempt + 1}/30): {exc}", flush=True)
            time.sleep(2)
    raise RuntimeError("Не вдалося підключитися до RDS warehouse")


def init_db():
    wait_for_db()
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id VARCHAR(32) PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                stock INT NOT NULL CHECK (stock >= 0),
                price INT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tx_state (
                tx_id VARCHAR(64) PRIMARY KEY,
                product_id VARCHAR(32) NOT NULL,
                qty INT NOT NULL,
                state VARCHAR(20) NOT NULL
            )
        """)
        cur.execute("INSERT IGNORE INTO products VALUES ('p1', 'Зарядна станція', 10, 1000)")
    conn.commit()
    conn.close()


@app.route("/admin/reset", methods=["POST"])
def reset():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM tx_state")
        cur.execute("REPLACE INTO products VALUES ('p1', 'Зарядна станція', 10, 1000)")
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"}), 200


@app.route("/state", methods=["GET"])
def state():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT id, stock FROM products")
        stock = {r["id"]: r["stock"] for r in cur.fetchall()}
        cur.execute("SELECT state, COUNT(*) AS cnt FROM tx_state GROUP BY state")
        txs = {r["state"]: r["cnt"] for r in cur.fetchall()}
    conn.close()
    return jsonify({"stock": stock, "tx_summary": txs}), 200


# --- РІВЕНЬ 1: Наївний (неатомарний) та атомарний варіанти резервування ---
@app.route("/reserve_naive", methods=["POST"])
def reserve_naive_l1():
    data = request.json
    pid, qty = data["product"], int(data["qty"])
    conn = get_db()
    try:
        # Крок 1: читання залишку без блокування рядка
        with conn.cursor() as cur:
            cur.execute("SELECT stock FROM products WHERE id = %s", (pid,))
            row = cur.fetchone()
            if not row or row["stock"] < qty:
                conn.rollback()
                return jsonify({"error": "out_of_stock"}), 409
            observed_stock = row["stock"]
        conn.commit()
        # Штучна затримка, що відкриває вікно для race condition (Сценарій 1.2)
        time.sleep(0.2)
        # Крок 2: перезапис значення на основі застарілого читання (lost update / overselling)
        new_stock = max(0, observed_stock - qty)
        with conn.cursor() as cur:
            cur.execute("UPDATE products SET stock = %s WHERE id = %s", (new_stock, pid))
        conn.commit()
        return jsonify({"status": "reserved_naive", "observed": observed_stock}), 200
    finally:
        conn.close()


@app.route("/reserve", methods=["POST"])
def reserve_l1():
    data = request.json
    pid, qty = data["product"], int(data["qty"])
    conn = get_db()
    try:
        with conn.cursor() as cur:
            # Атомарна перевірка і зменшення залишку одним оператором UPDATE на боці СУБД
            affected = cur.execute(
                "UPDATE products SET stock = stock - %s WHERE id = %s AND stock >= %s",
                (qty, pid, qty),
            )
            if affected == 0:
                conn.rollback()
                return jsonify({"error": "out_of_stock"}), 409
        conn.commit()
        return jsonify({"status": "reserved"}), 200
    finally:
        conn.close()


@app.route("/release", methods=["POST"])
def release_l1():
    data = request.json
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE products SET stock = stock + %s WHERE id = %s", (int(data["qty"]), data["product"]))
    conn.commit()
    conn.close()
    return jsonify({"status": "released"}), 200


# --- РІВЕНЬ 2: Протокол двофазного підтвердження (2PC Participant Contract) ---
@app.route("/tx/<tx_id>/prepare", methods=["POST"])
def tx_prepare(tx_id):
    data = request.json
    pid, qty = data["product"], int(data["qty"])
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM tx_state WHERE tx_id = %s FOR UPDATE", (tx_id,))
            existing = cur.fetchone()
            if existing:
                conn.commit()
                return jsonify({"vote": "YES" if existing["state"] == "PREPARED" else "NO"}), 200

            # Атомарний запис-резерв: зменшуємо stock, якщо товару достатньо, та фіксуємо PREPARED
            affected = cur.execute(
                "UPDATE products SET stock = stock - %s WHERE id = %s AND stock >= %s",
                (qty, pid, qty),
            )
            if affected == 0:
                cur.execute("INSERT INTO tx_state VALUES (%s, %s, %s, 'ABORTED')", (tx_id, pid, qty))
                conn.commit()
                return jsonify({"vote": "NO", "reason": "out_of_stock"}), 200

            cur.execute("INSERT INTO tx_state VALUES (%s, %s, %s, 'PREPARED')", (tx_id, pid, qty))
        conn.commit()
        return jsonify({"vote": "YES"}), 200
    finally:
        conn.close()


@app.route("/tx/<tx_id>/commit", methods=["POST"])
def tx_commit(tx_id):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tx_state WHERE tx_id = %s FOR UPDATE", (tx_id,))
            tx = cur.fetchone()
            if not tx:
                return jsonify({"error": "not_found"}), 404
            if tx["state"] == "PREPARED":
                cur.execute("UPDATE tx_state SET state = 'COMMITTED' WHERE tx_id = %s", (tx_id,))
                conn.commit()
            return jsonify({"state": "COMMITTED"}), 200
    finally:
        conn.close()


@app.route("/tx/<tx_id>/abort", methods=["POST"])
def tx_abort(tx_id):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tx_state WHERE tx_id = %s FOR UPDATE", (tx_id,))
            tx = cur.fetchone()
            if not tx:
                cur.execute("INSERT INTO tx_state VALUES (%s, 'p1', 0, 'ABORTED')", (tx_id,))
                conn.commit()
                return jsonify({"state": "ABORTED"}), 200
            if tx["state"] == "PREPARED":
                # Повертаємо зарезервований товар на склад і переводимо транзакцію в ABORTED
                cur.execute("UPDATE products SET stock = stock + %s WHERE id = %s", (tx["qty"], tx["product_id"]))
                cur.execute("UPDATE tx_state SET state = 'ABORTED' WHERE tx_id = %s", (tx_id,))
                conn.commit()
            return jsonify({"state": "ABORTED"}), 200
    finally:
        conn.close()


@app.route("/tx/<tx_id>", methods=["GET"])
def tx_status(tx_id):
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT state FROM tx_state WHERE tx_id = %s", (tx_id,))
        row = cur.fetchone()
    conn.close()
    if not row:
        return jsonify({"error": "unknown_tx"}), 404
    return jsonify({"state": row["state"]}), 200


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=8081, threaded=True)
