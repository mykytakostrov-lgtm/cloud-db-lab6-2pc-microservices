# shop_service.py — Мікросервіс «Магазин» (Порт 8080, Координатор 2PC + Відновлення + S3 Чеки)
import os, uuid, time, json, threading, requests, pymysql, boto3
from datetime import datetime, timezone
from flask import Flask, request, jsonify

app = Flask(__name__)
WAREHOUSE_URL = os.environ["WAREHOUSE_URL"] # http://<warehouse-ip>:8081
BANK_URL      = os.environ["BANK_URL"]      # http://<bank-ip>:8082
S3_BUCKET     = os.environ["S3_BUCKET"]
s3_client     = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1"))

def get_db():
    return pymysql.connect(
        host=os.environ["RDS_HOST"], user=os.environ["RDS_USER"],
        password=os.environ["RDS_PASS"], database="shop",
        cursorclass=pymysql.cursors.DictCursor, autocommit=True
    )

def init_db():
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                order_id VARCHAR(64) PRIMARY KEY,
                user_id VARCHAR(32) NOT NULL,
                product_id VARCHAR(32) NOT NULL,
                qty INT NOT NULL,
                status VARCHAR(20) NOT NULL -- PENDING | CONFIRMED | FAILED
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tx_log (
                tx_id VARCHAR(64) PRIMARY KEY,
                user_id VARCHAR(32) NOT NULL,
                product_id VARCHAR(32) NOT NULL,
                qty INT NOT NULL,
                amount INT NOT NULL,
                decision VARCHAR(20) NOT NULL, -- STARTED | COMMIT | ABORT
                wh_done TINYINT(1) DEFAULT 0,
                bank_done TINYINT(1) DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            )
        """)
    conn.close()

def save_receipt_to_s3(order_id, user_id, product_id, qty, amount):
    receipt = {
        "order_id": order_id, "user": user_id, "product": product_id,
        "qty": qty, "amount": amount, "status": "CONFIRMED",
        "timestamp": datetime.now(timezone.utc).isoformat()
    }
    s3_client.put_object(
        Bucket=S3_BUCKET, Key=f"receipts/{order_id}.json",
        Body=json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"),
        ContentType="application/json"
    )

def deliver_decision(tx_id, decision):
    """Фаза 2 2PC: надсилає commit або abort учасникам із повторами до успішного підтвердження."""
    action = "commit" if decision == "COMMIT" else "abort"
    wh_ok, bank_ok = False, False
    while not (wh_ok and bank_ok):
        if not wh_ok:
            try:
                r = requests.post(f"{WAREHOUSE_URL}/tx/{tx_id}/{action}", timeout=3)
                if r.status_code == 200: wh_ok = True
            except Exception as e:
                print(f"[2PC-RETRY] Warehouse {action} failed for {tx_id}: {e}", flush=True)
        if not bank_ok:
            try:
                r = requests.post(f"{BANK_URL}/tx/{tx_id}/{action}", timeout=3)
                if r.status_code == 200: bank_ok = True
            except Exception as e:
                print(f"[2PC-RETRY] Bank {action} failed for {tx_id}: {e}", flush=True)
        if not (wh_ok and bank_ok):
            time.sleep(5)

    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE tx_log SET wh_done=1, bank_done=1 WHERE tx_id=%s", (tx_id,))
    conn.close()

def coordinator_recovery_loop():
    """Фонове відновлення після перезапуску Магазину:
       - транзакції у стані STARTED (рішення не прийнято до збою) -> ABORT
       - транзакції у стані COMMIT або ABORT з незавершеною доставкою -> повторна доставка."""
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
                    # Якщо координатор впав до прийняття рішення — скасовуємо транзакцію (ABORT)
                    print(f"[RECOVERY] Знайдено незавершену транзакцію {tx_id} у стані STARTED -> ABORT", flush=True)
                    with conn.cursor() as cur:
                        cur.execute("UPDATE tx_log SET decision='ABORT' WHERE tx_id=%s", (tx_id,))
                        cur.execute("UPDATE orders SET status='FAILED' WHERE order_id=%s", (tx_id,))
                    decision = "ABORT"
                else:
                    print(f"[RECOVERY] Повторна доставка рішення {decision} для транзакції {tx_id}", flush=True)
                deliver_decision(tx_id, decision)
            conn.close()
        except Exception as e:
            print(f"[RECOVERY-ERROR] {e}", flush=True)
        time.sleep(5)

@app.route("/orders", methods=["POST"])
def create_order():
    data = request.json
    user_id, product_id, qty = data["user"], data["product"], int(data["qty"])
    amount = qty * 1000
    tx_id = f"ord-{uuid.uuid4().hex[:8]}"

    # 1. Записуємо нову транзакцію у журнал tx_log зі станом STARTED та замовлення PENDING
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO orders VALUES (%s, %s, %s, %s, 'PENDING')", (tx_id, user_id, product_id, qty))
        cur.execute("INSERT INTO tx_log (tx_id, user_id, product_id, qty, amount, decision) VALUES (%s,%s,%s,%s,%s,'STARTED')",
                    (tx_id, user_id, product_id, qty, amount))
    conn.close()

    # 2. Фаза 1 (PREPARE): опитуємо Склад і Банк
    votes_yes = True
    fail_reason = "service_unavailable"
    http_code = 503

    try:
        r_wh = requests.post(f"{WAREHOUSE_URL}/tx/{tx_id}/prepare", json={"product": product_id, "qty": qty}, timeout=3)
        wh_Body = r_wh.json()
        if r_wh.status_code != 200 or wh_Body.get("vote") != "YES":
            votes_yes = False
            fail_reason = wh_Body.get("reason", "out_of_stock")
            http_code = 409
    except Exception:
        votes_yes = False

    if votes_yes:
        try:
            r_bk = requests.post(f"{BANK_URL}/tx/{tx_id}/prepare", json={"user": user_id, "amount": amount}, timeout=3)
            bk_Body = r_bk.json()
            if r_bk.status_code != 200 or bk_Body.get("vote") != "YES":
                votes_yes = False
                fail_reason = bk_Body.get("reason", "insufficient_funds")
                http_code = 402
        except Exception:
            votes_yes = False
            fail_reason = "service_unavailable"
            http_code = 503

    # Вікно для імітації збою координатора або учасника (задається змінною DECISION_DELAY)
    delay = int(os.getenv("DECISION_DELAY", "0"))
    if delay > 0:
        print(f"[2PC] tx_id={tx_id} обидва учасники в PREPARED. Затримка DECISION_DELAY={delay}s...", flush=True)
        time.sleep(delay)

    # 3. Прийняття рішення та запис у журнал tx_log (Точка неповернення!)
    decision = "COMMIT" if votes_yes else "ABORT"
    order_status = "CONFIRMED" if votes_yes else "FAILED"
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE tx_log SET decision=%s WHERE tx_id=%s", (decision, tx_id))
        cur.execute("UPDATE orders SET status=%s WHERE order_id=%s", (order_status, tx_id))
    conn.close()

    # 4. Фаза 2 (COMMIT / ABORT): надсилаємо рішення учасникам (асинхронні повтори при недоступності)
    threading.Thread(target=deliver_decision, args=(tx_id, decision), daemon=True).start()

    if decision == "COMMIT":
        save_receipt_to_s3(tx_id, user_id, product_id, qty, amount)
        return jsonify({"order_id": tx_id, "status": "CONFIRMED"}), 201
    else:
        return jsonify({"error": fail_reason, "order_id": tx_id}), http_code

@app.route("/orders/<order_id>", methods=["GET"])
def get_order(order_id):
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM orders WHERE order_id=%s", (order_id,))
        row = cur.fetchone()
    conn.close()
    if not row: return jsonify({"error": "not_found"}), 404
    return jsonify({"order_id": row["order_id"], "user": row["user_id"], "product": row["product_id"], "qty": row["qty"], "status": row["status"]}), 200

@app.route("/state", methods=["GET"])
def get_state():
    wh = requests.get(f"{WAREHOUSE_URL}/state", timeout=3).json()
    bk = requests.get(f"{BANK_URL}/state", timeout=3).json()
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("SELECT status, COUNT(*) as cnt FROM orders GROUP BY status")
        counts = {"CONFIRMED": 0, "FAILED": 0, "PENDING": 0}
        for r in cur.fetchall(): counts[r["status"]] = r["cnt"]
    conn.close()
    return jsonify({"stock": wh["stock"], "balances": bk["balances"], "orders": counts}), 200

@app.route("/admin/reset", methods=["POST"])
def admin_reset():
    requests.post(f"{WAREHOUSE_URL}/admin/reset", timeout=3)
    requests.post(f"{BANK_URL}/admin/reset", timeout=3)
    conn = get_db()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM orders")
        cur.execute("DELETE FROM tx_log")
    conn.close()
    return jsonify({"status": "ok"}), 200

if __name__ == "__main__":
    init_db()
    threading.Thread(target=coordinator_recovery_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=8080, threaded=True)