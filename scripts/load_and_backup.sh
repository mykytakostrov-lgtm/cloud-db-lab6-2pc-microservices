#!/bin/bash
# 1) load_sale.sh - Скрипт конкурентного навантаження для Сценаріїв 1.2 та 2.6 (20 одночасних покупців u1..u20)
SHOP_URL="${1:-http://localhost:8080}"
echo "[INFO] Скидання стану системи до початкових даних (POST /admin/reset)..."
curl -s -X POST "$SHOP_URL/admin/reset" && echo ""

start_ts=$(date +%s%3N)
for i in $(seq 1 20); do
  (
    resp=$(curl -s -w " HTTP_CODE:%{http_code}" -X POST "$SHOP_URL/orders" \
      -H "Content-Type: application/json" \
      -d "{\"user\": \"u$i\", \"product\": \"p1\", \"qty\": 1}")
    echo "Покупець u$i -> $resp"
  ) &
done
wait
end_ts=$(date +%s%3N)
echo "[INFO] Усі 20 паралельних запитів завершено за $((end_ts - start_ts)) мс."
echo "[INFO] Перевірка зведеного стану системи (GET /state):"
curl -s "$SHOP_URL/state" | python3 -m json.tool

#!/bin/bash
# 2) backup.sh - Резервне копіювання баз даних RDS (shop, warehouse, bank) у бакет Amazon S3
set -e
TS=$(date +%Y-%m-%d_%H-%M-%S)
mysqldump -h "$RDS_HOST" -u "$RDS_USER" -p"$RDS_PASS" --databases shop warehouse bank > "/tmp/rds_backup_$TS.sql"
aws s3 cp "/tmp/rds_backup_$TS.sql" "s3://$S3_BUCKET/backups/rds_backup_$TS.sql"
rm -f "/tmp/rds_backup_$TS.sql"
