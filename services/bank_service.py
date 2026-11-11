# bank_service.py — Мікросервіс «Банк» (Порт 8082, Учасник 2PC + API Рівня 1)
import os, pymysql
from flask import Flask, request, jsonify

app = Flask(__name__)

def get_db():
    return pymysql.connect(
        host=os.environ["RDS_HOST"], user=os.environ["RDS_USER"],
        password=os.environ["RDS_PASS"], database="bank",
        cursorclass=pymysql.cursors.DictCursor, autocommit=False
    )

def init_db():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                user_id VARCHAR(32) PRIMARY KEY,
                balance INT NOT NULL CHECK (balance >= 0)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tx_state (
                tx_id VARCHAR(64) PRIMARY KEY,
                user_id VARCHAR(32) NOT NULL,
                amount INT NOT NULL,
                state VARCHAR(20) NOT NULL -- PREPARED | COMMITTED | ABORTED
            )
        """)
        for i in range(1, 21):
            cur.execute("INSERT IGNORE INTO accounts VALUES (%s, 1500)", (f"u{i}",))
    conn.commit()
    conn.close()

@app.route("/admin/reset", methods=["POST"])
def reset():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM tx_state")
        for i in range(1, 21):
            cur.execute("REPLACE INTO accounts VALUES (%s, 1500)", (f"u{i}",))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"}), 200

@app.route("/state", methods=["GET"])
def state():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT user_id, balance FROM accounts ORDER BY LENGTH(user_id), user_id")
        balances = {r["user_id"]: r["balance"] for r in cur.fetchall()}
    conn.close()
    return jsonify({"balances": balances}), 200

# --- РІВЕНЬ 1: Атомарне списання коштів ---
@app.route("/charge", methods=["POST"])
def charge_l1():
    data = request.json
    uid, amount = data["user"], int(data["amount"])
    conn = get_db()
    try:
        with conn.cursor() as cur:
            affected = cur.execute(
                "UPDATE accounts SET balance = balance - %s WHERE user_id = %s AND balance >= %s",
                (amount, uid, amount)
            )
            if affected == 0:
                conn.rollback()
                return jsonify({"error": "insufficient_funds"}), 402
        conn.commit()
        return jsonify({"status": "charged"}), 200
    finally:
        conn.close()

# --- РІВЕНЬ 2: Протокол двофазного підтвердження (2PC Participant Contract) ---
@app.route("/tx/<tx_id>/prepare", methods=["POST"])
def tx_prepare(tx_id):
    data = request.json
    uid, amount = data["user"], int(data["amount"])
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM tx_state WHERE tx_id = %s FOR UPDATE", (tx_id,))
            existing = cur.fetchone()
            if existing:
                conn.commit()
                return jsonify({"vote": "YES" if existing["state"] == "PREPARED" else "NO"}), 200

            affected = cur.execute(
                "UPDATE accounts SET balance = balance - %s WHERE user_id = %s AND balance >= %s",
                (amount, uid, amount)
            )
            if affected == 0:
                cur.execute("INSERT INTO tx_state VALUES (%s, %s, %s, 'ABORTED')", (tx_id, uid, amount))
                conn.commit()
                return jsonify({"vote": "NO", "reason": "insufficient_funds"}), 200

            cur.execute("INSERT INTO tx_state VALUES (%s, %s, %s, 'PREPARED')", (tx_id, uid, amount))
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
                cur.execute("INSERT INTO tx_state VALUES (%s, 'u1', 0, 'ABORTED')", (tx_id,))
                conn.commit()
                return jsonify({"state": "ABORTED"}), 200
            if tx["state"] == "PREPARED":
                cur.execute("UPDATE accounts SET balance = balance + %s WHERE user_id = %s", (tx["amount"], tx["user_id"]))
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
    app.run(host="0.0.0.0", port=8082, threaded=True)