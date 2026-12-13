import os
import json
import psycopg
from dotenv import load_dotenv

load_dotenv()
CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB")

SAMPLE_NORMS = [
    # 1. Định mức Hạ tầng (INFRA)
    {
        "item_code": "INFRA_APP_NODE",
        "category": "INFRA",
        "item_name": "Application Server Node (8 vCPU, 16GB RAM, 200GB SSD)",
        "unit": "VM / Năm",
        "unit_price": 36000000,
        "sizing_rule": {"max_ccu_per_node": 500, "min_nodes": 2} # Tối thiểu 2 node chạy HA
    },
    {
        "item_code": "INFRA_DB_CLUSTER",
        "category": "INFRA",
        "item_name": "Database Server Cluster Primary/Standby (16 vCPU, 64GB RAM)",
        "unit": "Cụm / Năm",
        "unit_price": 95000000,
        "sizing_rule": {"max_ccu_per_cluster": 3000}
    },
    {
        "item_code": "INFRA_STORAGE_TB",
        "category": "INFRA",
        "item_name": "Lưu trữ SAN/Object Storage tốc độ cao (kèm Backup)",
        "unit": "TB / Năm",
        "unit_price": 12000000,
        "sizing_rule": {"backup_multiplier": 1.5}
    },
    # 2. Định mức License Phần mềm (LICENSE)
    {
        "item_code": "LIC_CORE_BASE",
        "category": "LICENSE",
        "item_name": "Bản quyền nền tảng phần mềm lõi (Core Platform License)",
        "unit": "Gói",
        "unit_price": 250000000,
        "sizing_rule": {"included_users": 200}
    },
    {
        "item_code": "LIC_NAMED_USER",
        "category": "LICENSE",
        "item_name": "Bản quyền người dùng mở rộng (trên 200 user)",
        "unit": "User",
        "unit_price": 850000,
        "sizing_rule": {}
    },
    # 3. Định mức Nhân sự Phát triển & Triển khai (MAN_DAY)
    {
        "item_code": "MD_DEV_SENIOR",
        "category": "MAN_DAY",
        "item_name": "Kỹ sư phát triển tính năng tùy biến (Customization Dev)",
        "unit": "Man-day",
        "unit_price": 3500000,
        "sizing_rule": {}
    },
    {
        "item_code": "MD_BA_QC",
        "category": "MAN_DAY",
        "item_name": "Phân tích nghiệp vụ & Kiểm thử (BA/QC - 35% effort Dev)",
        "unit": "Man-day",
        "unit_price": 2800000,
        "sizing_rule": {"ratio_to_dev": 0.35}
    },
    {
        "item_code": "MD_DEPLOY_TRAIN",
        "category": "MAN_DAY",
        "item_name": "Cài đặt hệ thống, chuyển đổi dữ liệu & Đào tạo HDSD",
        "unit": "Man-day",
        "unit_price": 2500000,
        "sizing_rule": {"base_days": 10}
    }
]


def seed_norms():
    sql = """
    INSERT INTO pricing_norms (item_code, category, item_name, unit, unit_price, sizing_rule)
    VALUES (%s, %s, %s, %s, %s, %s::jsonb)
    ON CONFLICT (item_code) DO UPDATE SET
        category = EXCLUDED.category,
        item_name = EXCLUDED.item_name,
        unit = EXCLUDED.unit,
        unit_price = EXCLUDED.unit_price,
        sizing_rule = EXCLUDED.sizing_rule;
    """
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            for n in SAMPLE_NORMS:
                cur.execute(
                    sql,
                    (
                        n["item_code"],
                        n["category"],
                        n["item_name"],
                        n["unit"],
                        n["unit_price"],
                        json.dumps(n["sizing_rule"], ensure_ascii=False),
                    ),
                )
        conn.commit()
    print(f"✅ Đã nạp thành công {len(SAMPLE_NORMS)} định mức chuẩn vào bảng pricing_norms!")


if __name__ == "__main__":
    seed_norms()