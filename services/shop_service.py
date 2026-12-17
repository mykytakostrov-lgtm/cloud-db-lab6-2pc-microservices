# shop_service.py - Мікросервіс "Магазин" (Порт 8080, Рівень 1 + Координатор 2PC + S3 Чеки)
import os
import uuid
import time
import json
import threading
import requests
import pymysql
import boto3
from datetime import datetime, timezone
from flask import Flask, request, jsonify

app = Flask(__name__)
WAREHOUSE_URL = os.environ["WAREHOUSE_URL"]
BANK_URL = os.environ["BANK_URL"]
S3_BUCKET = os.environ["S3_BUCKET"]
BOOT_ID = uuid.uuid4().hex[:12]

s3_client = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1"))
deliver_lock = threading.Lock()
active_deliveries = set()


def get_db(use_db=True):
    kwargs = dict(
        host=os.environ["RDS_HOST"],
        user=os.environ["RDS_USER"],
        password=os.environ["RDS_PASS"],
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )
    if use_db:
        kwargs["database"] = "shop"
    return pymysql.connect(**kwargs)


def wait_for_db():
    for attempt in range(30):
        try:
            conn = get_db(use_db=False)
            with conn.cursor() as cur:
                cur.execute(
                    "CREATE DATABASE IF NOT EXISTS shop "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            conn.close()
            return
        except Exception as exc:
            print(f"[SHOP] Очікування RDS ({attempt + 1}/30): {exc}", flush=True)
            time.sleep(2)
    raise RuntimeError("Не вдалося підключитися до RDS shop")


def init_db():
    wait_for_db()
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                order_id VARCHAR(64) PRIMARY KEY,
                user_id VARCHAR(32) NOT NULL,
                product_id VARCHAR(32) NOT NULL,
                qty INT NOT NULL,
                status VARCHAR(20) NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tx_log (
                tx_id VARCHAR(64) PRIMARY KEY,
                boot_id VARCHAR(32) NOT NULL DEFAULT '',
                user_id VARCHAR(32) NOT NULL,
                product_id VARCHAR(32) NOT NULL,
                qty INT NOT NULL,
                amount INT NOT NULL,
                decision VARCHAR(20) NOT NULL,
                wh_done TINYINT(1) DEFAULT 0,
                bank_done TINYINT(1) DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS service_config (
                k VARCHAR(32) PRIMARY KEY,
                v VARCHAR(64) NOT NULL
            )
        """)
        cur.execute("INSERT IGNORE INTO service_config VALUES ('tx_mode', 'l2_2pc')")
    conn.close()


def get_tx_mode():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT v FROM service_config WHERE k='tx_mode'")
        row = cur.fetchone()
    conn.close()
    return row["v"] if row else "l2_2pc"


def save_receipt_to_s3(order_id, user_id, product_id, qty, amount, mode):
    receipt = {
        "order_id": order_id,
        "user": user_id,
        "product": product_id,
        "qty": qty,
        "amount": amount,
        "mode": mode,
        "status": "CONFIRMED",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    s3_client.put_object(
        Bucket=S3_BUCKET,
        Key=f"receipts/{order_id}.json",
        Body=json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"),
        ContentType="application/json",
    )


def deliver_decision(tx_id, decision):
    """Фаза 2 2PC: надсилає commit або abort учасникам із повторами до підтвердження."""
    with deliver_lock:
        if tx_id in active_deliveries:
            return
        active_deliveries.add(tx_id)
    try:
        action = "commit" if decision == "COMMIT" else "abort"
        wh_ok, bank_ok = False, False
        while not (wh_ok and bank_ok):
            if not wh_ok:
                try:
                    r = requests.post(f"{WAREHOUSE_URL}/tx/{tx_id}/{action}", timeout=3)
                    if r.status_code == 200:
                        wh_ok = True
                except Exception as e:
                    print(f"[2PC-RETRY] Warehouse {action} failed for {tx_id}: {e}", flush=True)
            if not bank_ok:
                try:
                    r = requests.post(f"{BANK_URL}/tx/{tx_id}/{action}", timeout=3)
                    if r.status_code == 200:
                        bank_ok = True
                except Exception as e:
                    print(f"[2PC-RETRY] Bank {action} failed for {tx_id}: {e}", flush=True)
            if not (wh_ok and bank_ok):
                time.sleep(5)

        conn = get_db()
        with conn.cursor() as cur:
            cur.execute("UPDATE tx_log SET wh_done=1, bank_done=1 WHERE tx_id=%s", (tx_id,))
        conn.close()
        print(f"[2PC-DONE] tx_id={tx_id} рішення {decision} підтверджено обома учасниками", flush=True)
    finally:
        with deliver_lock:
            active_deliveries.discard(tx_id)


def coordinator_recovery_loop():
    """Відновлення після перезапуску Магазину:
       - транзакції STARTED з попереднього запуску (boot_id != BOOT_ID) -> ABORT
       - транзакції COMMIT або ABORT з wh_done=0 або bank_done=0 -> повторна доставка."""
    while True:
        try:
            conn = get_db()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM tx_log WHERE wh_done=0 OR bank_done=0")
                pending_txs = cur.fetchall()
            for tx in pending_txs:
                tx_id = tx["tx_id"]
                decision = tx["decision"]
                if decision == "STARTED":
                    if tx["boot_id"] == BOOT_ID:
                        continue
                    print(f"[RECOVERY] Знайдено незавершену транзакцію {tx_id} у стані STARTED -> ABORT", flush=True)
                    with conn.cursor() as cur:
                        cur.execute("UPDATE tx_log SET decision='ABORT' WHERE tx_id=%s", (tx_id,))
                        cur.execute("UPDATE orders SET status='FAILED' WHERE order_id=%s", (tx_id,))
                    decision = "ABORT"
                else:
                    with deliver_lock:
                        already_running = tx_id in active_deliveries
                    if already_running:
                        continue
                    print(f"[RECOVERY] Повторна доставка рішення {decision} для транзакції {tx_id}", flush=True)
                threading.Thread(target=deliver_decision, args=(tx_id, decision), daemon=True).start()
            conn.close()
        except Exception as e:
            print(f"[RECOVERY-ERROR] {e}", flush=True)
        time.sleep(5)


def handle_order_level1(tx_id, user_id, product_id, qty, amount, mode):
    """Рівень 1: послідовний виклик Складу і Банку з компенсуючим /release при відмові Банку."""
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO orders VALUES (%s, %s, %s, %s, 'PENDING')", (tx_id, user_id, product_id, qty))
    conn.close()

    wh_ep = "reserve_naive" if mode == "l1_naive" else "reserve"
    try:
        r_wh = requests.post(f"{WAREHOUSE_URL}/{wh_ep}", json={"product": product_id, "qty": qty}, timeout=5)
    except Exception:
        _set_order_status(tx_id, "FAILED")
        return jsonify({"error": "service_unavailable", "order_id": tx_id}), 503

    if r_wh.status_code != 200:
        _set_order_status(tx_id, "FAILED")
        return jsonify({"error": "out_of_stock", "order_id": tx_id}), 409

    try:
        r_bk = requests.post(f"{BANK_URL}/charge", json={"user": user_id, "amount": amount}, timeout=5)
    except Exception:
        try:
            requests.post(f"{WAREHOUSE_URL}/release", json={"product": product_id, "qty": qty}, timeout=3)
        except Exception:
            pass
        _set_order_status(tx_id, "FAILED")
        return jsonify({"error": "service_unavailable", "order_id": tx_id}), 503

    if r_bk.status_code != 200:
        # Компенсуюча дія: повертаємо зарезервований товар на Склад
        requests.post(f"{WAREHOUSE_URL}/release", json={"product": product_id, "qty": qty}, timeout=3)
        _set_order_status(tx_id, "FAILED")
        return jsonify({"error": "insufficient_funds", "order_id": tx_id}), 402

    _set_order_status(tx_id, "CONFIRMED")
    save_receipt_to_s3(tx_id, user_id, product_id, qty, amount, mode)
    return jsonify({"order_id": tx_id, "status": "CONFIRMED", "mode": mode}), 201


def _set_order_status(order_id, status):
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE orders SET status=%s WHERE order_id=%s", (status, order_id))
    conn.close()


@app.route("/orders", methods=["POST"])
def create_order():
    data = request.json
    user_id, product_id, qty = data["user"], data["product"], int(data["qty"])
    amount = qty * 1000
    tx_id = f"ord-{uuid.uuid4().hex[:8]}"
    mode = get_tx_mode()

    if mode in ("l1_naive", "l1_atomic"):
        return handle_order_level1(tx_id, user_id, product_id, qty, amount, mode)

    # 1. Запис транзакції у журнал tx_log зі станом STARTED та замовлення PENDING
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO orders VALUES (%s, %s, %s, %s, 'PENDING')", (tx_id, user_id, product_id, qty))
        cur.execute(
            "INSERT INTO tx_log (tx_id, boot_id, user_id, product_id, qty, amount, decision) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'STARTED')",
            (tx_id, BOOT_ID, user_id, product_id, qty, amount),
        )
    conn.close()

    # 2. Фаза 1 (PREPARE): опитування Складу та Банку
    votes_yes = True
    fail_reason = "service_unavailable"
    http_code = 503

    try:
        r_wh = requests.post(f"{WAREHOUSE_URL}/tx/{tx_id}/prepare", json={"product": product_id, "qty": qty}, timeout=3)
        wh_body = r_wh.json()
        if r_wh.status_code != 200 or wh_body.get("vote") != "YES":
            votes_yes = False
            fail_reason = wh_body.get("reason", "out_of_stock")
            http_code = 409
    except Exception:
        votes_yes = False

    if votes_yes:
        try:
            r_bk = requests.post(f"{BANK_URL}/tx/{tx_id}/prepare", json={"user": user_id, "amount": amount}, timeout=3)
            bk_body = r_bk.json()
            if r_bk.status_code != 200 or bk_body.get("vote") != "YES":
                votes_yes = False
                fail_reason = bk_body.get("reason", "insufficient_funds")
                http_code = 402
        except Exception:
            votes_yes = False
            fail_reason = "service_unavailable"
            http_code = 503

    # Затримка перед рішенням (імітація збою координатора або учасника при обох PREPARED)
    delay = int(os.getenv("DECISION_DELAY", "0"))
    if delay > 0 and votes_yes:
        print(f"[2PC] tx_id={tx_id} обидва учасники в PREPARED. Затримка DECISION_DELAY={delay}s...", flush=True)
        time.sleep(delay)

    # 3. Запис остаточного рішення у tx_log
    decision = "COMMIT" if votes_yes else "ABORT"
    order_status = "CONFIRMED" if votes_yes else "FAILED"
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE tx_log SET decision=%s WHERE tx_id=%s", (decision, tx_id))
        cur.execute("UPDATE orders SET status=%s WHERE order_id=%s", (order_status, tx_id))
    conn.close()

    # 4. Фаза 2 (COMMIT / ABORT): доставка рішення учасникам
    threading.Thread(target=deliver_decision, args=(tx_id, decision), daemon=True).start()

    if decision == "COMMIT":
        save_receipt_to_s3(tx_id, user_id, product_id, qty, amount, mode)
        return jsonify({"order_id": tx_id, "status": "CONFIRMED"}), 201
    return jsonify({"error": fail_reason, "order_id": tx_id}), http_code


@app.route("/orders/<order_id>", methods=["GET"])
def get_order(order_id):
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM orders WHERE order_id=%s", (order_id,))
        row = cur.fetchone()
    conn.close()
    if not row:
        return jsonify({"error": "not_found"}), 404
    return jsonify({
        "order_id": row["order_id"], "user": row["user_id"],
        "product": row["product_id"], "qty": row["qty"], "status": row["status"],
    }), 200


@app.route("/tx_log", methods=["GET"])
def get_tx_log():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT tx_id, boot_id, user_id, qty, amount, decision, wh_done, bank_done FROM tx_log ORDER BY updated_at")
        rows = cur.fetchall()
    conn.close()
    return jsonify({
        "boot_id": BOOT_ID,
        "mode": get_tx_mode(),
        "decision_delay": int(os.getenv("DECISION_DELAY", "0")),
        "tx_log": rows,
    }), 200


@app.route("/state", methods=["GET"])
def get_state():
    wh = {}
    bk = {}
    try:
        wh = requests.get(f"{WAREHOUSE_URL}/state", timeout=3).json()
    except Exception as e:
        wh = {"stock": "unreachable", "error": str(e)}
    try:
        bk = requests.get(f"{BANK_URL}/state", timeout=3).json()
    except Exception as e:
        bk = {"balances": "unreachable", "error": str(e)}

    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT status, COUNT(*) AS cnt FROM orders GROUP BY status")
        counts = {"CONFIRMED": 0, "FAILED": 0, "PENDING": 0}
        for r in cur.fetchall():
            counts[r["status"]] = r["cnt"]
    conn.close()
    return jsonify({
        "mode": get_tx_mode(),
        "stock": wh.get("stock"),
        "balances": bk.get("balances"),
        "orders": counts,
        "wh_tx": wh.get("tx_summary", {}),
        "bank_tx": bk.get("tx_summary", {}),
    }), 200


@app.route("/admin/mode", methods=["POST"])
def set_mode():
    data = request.json or {}
    mode = data.get("mode", "l2_2pc")
    if mode not in ("l1_naive", "l1_atomic", "l2_2pc"):
        return jsonify({"error": "invalid_mode"}), 400
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("REPLACE INTO service_config VALUES ('tx_mode', %s)", (mode,))
    conn.close()
    return jsonify({"status": "ok", "mode": mode}), 200


@app.route("/admin/reset", methods=["POST"])
def admin_reset():
    data = request.get_json(silent=True) or {}
    requests.post(f"{WAREHOUSE_URL}/admin/reset", timeout=3)
    requests.post(f"{BANK_URL}/admin/reset", timeout=3)
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM orders")
        cur.execute("DELETE FROM tx_log")
        if "mode" in data and data["mode"] in ("l1_naive", "l1_atomic", "l2_2pc"):
            cur.execute("REPLACE INTO service_config VALUES ('tx_mode', %s)", (data["mode"],))
    conn.close()
    return jsonify({"status": "ok", "mode": get_tx_mode()}), 200


if __name__ == "__main__":
    init_db()
    threading.Thread(target=coordinator_recovery_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=8080, threaded=True)
