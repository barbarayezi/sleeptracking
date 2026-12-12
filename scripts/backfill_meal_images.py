"""
批量补算「有图但未做 AI 分析」的餐食（视觉路径）。

使用场景：当阿里云百炼（MaaS）额度耗尽时，用户照常上传餐食照片并保存，
但不点「AI 结算」——图片已落库到 meal_images，AI 营养字段留空。
等额度恢复后，跑本脚本一次性把这批餐食用视觉模型补算出来。

与 backfill_meal_ai_scores.py 的关系：
- 那个脚本只补「纯文字餐食」（走 analyze_meal 文本路径，要求 meal_content 非空）。
- 本脚本只补「有图片的餐食」（走 analyze_meal_images 视觉路径），即便 meal_content 为空也能识别。

幂等性：默认只处理 ai_analyzed_at IS NULL 且有图片的餐食；已分析过的跳过。
--force 会重新用图片覆盖所有有图餐食（视觉识别比旧文字识别更准，可放心用）。
--limit N 只处理前 N 条（先小批量试跑）。

连接：与 backfill_meal_ai_scores.py 一样直连 Turso（不 import database.py，
避免 load_dotenv 副作用）。LLM 视觉凭据来自 ~/.claude/settings.json 或
LLM_VISION_* / LLM_* 环境变量（复用 nutrition._load_vision_config）。

运行（用 sleeptracking venv 的 python，需有 libsql）：
    /Users/barbara/.workbuddy/binaries/python/envs/sleeptracking/bin/python3 scripts/backfill_meal_images.py
    /Users/barbara/.workbuddy/binaries/python/envs/sleeptracking/bin/python3 scripts/backfill_meal_images.py --limit 5
    /Users/barbara/.workbuddy/binaries/python/envs/sleeptracking/bin/python3 scripts/backfill_meal_images.py --force
"""

import json
import os
import socket
import sys
import time
from datetime import datetime, timezone

import argparse

# ── 1. 安全超时：Turso 无 socket 超时可能永久挂起，拖垮所有线程 ──
socket.setdefaulttimeout(20)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models import nutrition as nutrition  # noqa: E402  (仅依赖 stdlib，安全)


def _load_env(path):
    env = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def main():
    parser = argparse.ArgumentParser(description="用视觉模型批量补算有图未分析的餐食。")
    parser.add_argument("--limit", type=int, default=0,
                        help="只处理前 N 条（0 = 全部）。建议先 --limit 5 试跑。")
    parser.add_argument("--force", action="store_true",
                        help="重算所有有图餐食（覆盖已分析的，视觉识别更准）。")
    args = parser.parse_args()

    env = _load_env(".env")
    turso_url = env.get("TURSO_URL")
    turso_token = env.get("TURSO_AUTH_TOKEN")
    if not (turso_url and turso_token):
        print("ERROR: .env 缺少 TURSO_URL / TURSO_AUTH_TOKEN")
        sys.exit(1)

    if not nutrition.is_configured():
        print("ERROR: LLM 未配置（无 LLM_* 环境变量，且 ~/.claude/settings.json 无网关凭据）。")
        sys.exit(1)

    try:
        import libsql as lib
    except ImportError:
        import libsql_experimental as lib

    # Turso Hrana 连接偶发抖动（曾见 tcp connect 10060），初始连接重试 5 次。
    conn = None
    last_err = None
    for attempt in range(1, 6):
        try:
            conn = lib.connect(turso_url, auth_token=turso_token)
            conn.execute("SELECT 1").fetchone()
            last_err = None
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            print(f"连接失败(第{attempt}次): {str(e)[:90]}")
            time.sleep(2)
    if conn is None:
        print(f"ERROR: 无法连接 Turso：{last_err}")
        sys.exit(1)

    # 有图且未分析的餐食：默认要求 ai_analyzed_at IS NULL。
    # --force 时去掉该条件，重新覆盖所有有图餐食。
    where = (
        "m.ai_analyzed_at IS NULL" if not args.force
        else "1=1"
    )
    cursor = conn.execute(
        f"""
        SELECT DISTINCT m.id, m.meal_name, m.meal_content, m.meal_quantity, m.meal_type
        FROM meal_records m
        JOIN meal_images i ON i.meal_id = m.id
        WHERE {where}
        ORDER BY m.id
        """
    )
    cols = [c[0] for c in cursor.description] if cursor.description else []
    idx = {name: i for i, name in enumerate(cols)}
    rows = cursor.fetchall()

    if args.limit and args.limit > 0:
        rows = rows[: args.limit]

    total = len(rows)
    print(f"待补算（有图餐食）: {total} 条" + ("  [--force]" if args.force else ""))
    if total == 0:
        print("没有需要补算的记录了。")
        return

    ok = 0
    fail = 0
    skipped = 0

    for i, r in enumerate(rows, 1):
        rid = r[idx["id"]]
        name = r[idx["meal_name"]] or ""
        qty = r[idx["meal_quantity"]] or "normal"
        mtype = r[idx["meal_type"]] or ""

        # 取该餐全部图片，按 before / after 分组。
        ic = conn.execute(
            "SELECT role, image_blob FROM meal_images WHERE meal_id = ? ORDER BY id",
            (rid,),
        )
        before, after = [], []
        for irow in ic.fetchall():
            role = (irow[0] or "before").lower()
            blob = irow[1]
            if not blob:
                continue
            (after if role == "after" else before).append(blob)

        if not before and not after:
            skipped += 1
            print(f"[{i}/{total}] id={rid} 跳过：无有效图片字节")
            continue

        try:
            res = nutrition.analyze_meal_images(
                before, after,
                meal_name=name,
                meal_quantity=qty,
                meal_type=mtype,
            )
            if not res.get("ok"):
                fail += 1
                err = str(res.get("error") or "")
                print(f"[{i}/{total}] id={rid} 失败：{err}")
                # 额度/鉴权问题：继续试剩下的只会同样失败，立刻收工。
                if nutrition.is_quota_error(err):
                    print(f"\n⛔ 检测到额度不足 / 鉴权失败，本轮提前结束。"
                          f"剩余 {total - i} 条仍为未分析，额度恢复后重跑本脚本即可。")
                    break
                continue

            d = res["data"]
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                UPDATE meal_records SET
                    meal_content = COALESCE(NULLIF(?, ''), meal_content),
                    health_score = ?,
                    calorie_kcal = ?,
                    protein_g = ?,
                    fat_g = ?,
                    carbs_g = ?,
                    items_json = ?,
                    ai_pros = ?,
                    ai_cons = ?,
                    ai_suggestion = ?,
                    ai_analyzed_at = ?
                WHERE id = ?
                """,
                (
                    d.get("meal_content") or "",
                    d["score"],
                    d["kcal"],
                    d["protein_g"],
                    d["fat_g"],
                    d["carbs_g"],
                    json.dumps(d["items"], ensure_ascii=False) if d["items"] else None,
                    d["pros"],
                    d["cons"],
                    d["suggestion"],
                    now,
                    rid,
                ),
            )
            conn.commit()
            ok += 1
            print(f"[{i}/{total}] id={rid} ok  score={d['score']}  kcal={d['kcal']:.0f}  "
                  f"(图 {len(before)}前/{len(after)}后)")
        except Exception as e:  # noqa: BLE001
            fail += 1
            print(f"[{i}/{total}] id={rid} 异常：{e}")
            if nutrition.is_quota_error(str(e)):
                print(f"\n⛔ 检测到额度不足 / 鉴权失败，本轮提前结束。"
                      f"剩余 {total - i} 条仍为未分析，额度恢复后重跑本脚本即可。")
                break
            # 继续；该行 ai_analyzed_at 仍为 NULL，重跑可补齐。

        time.sleep(0.3)  # 温和节奏，避免打爆网关

    conn.close()
    print("\n========== 汇总 ==========")
    print(f"成功: {ok}")
    print(f"失败: {fail}")
    print(f"跳过(无图): {skipped}")
    print(f"总计: {total}")
    if fail:
        print("\n提示：直接重跑本脚本即可补齐失败的记录（幂等，默认只处理仍为 NULL 的行）。")


if __name__ == "__main__":
    main()
