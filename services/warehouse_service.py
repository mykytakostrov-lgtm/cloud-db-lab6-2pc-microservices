# warehouse_service.py — Мікросервіс «Склад» (Порт 8081, Учасник 2PC + API Рівня 1)
import os, pymysql
from flask import Flask, request, jsonify

app = Flask(__name__)

def get_db():
    return pymysql.connect(
        host=os.environ["RDS_HOST"], user=os.environ["RDS_USER"],
        password=os.environ["RDS_PASS"], database="warehouse",
        cursorclass=pymysql.cursors.DictCursor, autocommit=False
    )

def init_db():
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
                state VARCHAR(20) NOT NULL -- PREPARED | COMMITTED | ABORTED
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
        cur.execute("SELECT state, COUNT(*) as cnt FROM tx_state GROUP BY state")
        txs = {r["state"]: r["cnt"] for r in cur.fetchall()}
    conn.close()
    return jsonify({"stock": stock, "tx_summary": txs}), 200

# --- РІВЕНЬ 1: Атомарне резервування та компенсуюче повернення ---
@app.route("/reserve", methods=["POST"])
def reserve_l1():
    data = request.json
    pid, qty = data["product"], int(data["qty"])
    conn = get_db()
    try:
        with conn.cursor() as cur:
            # Атомарна перевірка і зменшення залишку одним оператором UPDATE на боці СУБД:
            affected = cur.execute(
                "UPDATE products SET stock = stock - %s WHERE id = %s AND stock >= %s",
                (qty, pid, qty)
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

            # Атомарний запис-резерв: зменшуємо stock, якщо вистачає товару, і зберігаємо PREPARED
            affected = cur.execute(
                "UPDATE products SET stock = stock - %s WHERE id = %s AND stock >= %s",
                (qty, pid, qty)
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
                # Повертаємо утриманий товар на склад і переводимо транзакцію в ABORTED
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