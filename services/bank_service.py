# bank_service.py - Мікросервіс "Банк" (Порт 8082, Учасник 2PC + API Рівня 1)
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
        kwargs["database"] = "bank"
    return pymysql.connect(**kwargs)


def wait_for_db():
    for attempt in range(30):
        try:
            conn = get_db(use_db=False)
            with conn.cursor() as cur:
                cur.execute(
                    "CREATE DATABASE IF NOT EXISTS bank "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            conn.commit()
            conn.close()
            return
        except Exception as exc:
            print(f"[BANK] Очікування RDS ({attempt + 1}/30): {exc}", flush=True)
            time.sleep(2)
    raise RuntimeError("Не вдалося підключитися до RDS bank")


def init_db():
    wait_for_db()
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
                state VARCHAR(20) NOT NULL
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
        cur.execute("SELECT state, COUNT(*) AS cnt FROM tx_state GROUP BY state")
        txs = {r["state"]: r["cnt"] for r in cur.fetchall()}
    conn.close()
    return jsonify({"balances": balances, "tx_summary": txs}), 200


# --- РІВЕНЬ 1: Атомарне списання та компенсуюче повернення ---
@app.route("/charge", methods=["POST"])
def charge_l1():
    data = request.json
    uid, amount = data["user"], int(data["amount"])
    conn = get_db()
    try:
        with conn.cursor() as cur:
            affected = cur.execute(
                "UPDATE accounts SET balance = balance - %s WHERE user_id = %s AND balance >= %s",
                (amount, uid, amount),
            )
            if affected == 0:
                conn.rollback()
                return jsonify({"error": "insufficient_funds"}), 402
        conn.commit()
        return jsonify({"status": "charged"}), 200
    finally:
        conn.close()


@app.route("/refund", methods=["POST"])
def refund_l1():
    data = request.json
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE accounts SET balance = balance + %s WHERE user_id = %s", (int(data["amount"]), data["user"]))
    conn.commit()
    conn.close()
    return jsonify({"status": "refunded"}), 200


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
                (amount, uid, amount),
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
