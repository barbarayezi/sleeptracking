"""
LLM 用量报表：今天 / 最近 7 天 / 最近 30 天 / 累计。

为什么需要它：
    TokenHub（tokenhub.tencentmaas.com）没有余额/用量查询接口
    （/v1/usage、/user/balance、/v1/credits 全部 404），**剩余额度拿不到**。
    能拿到并且准确的只有每次响应里的 usage。本脚本读 ai_usage_log 汇总：
    「用了多少」可以说准，「还能用多少」谁也说不准。

运行（需 libsql_experimental / libsql）：
    /Users/barbara/.workbuddy/binaries/python/envs/sleeptracking/bin/python3 scripts/ai_usage_report.py
    ... ai_usage_report.py --days 14     # 自定义每日明细窗口

备注：ai_usage_log 从 2026-11-05 才开始记录，之前的历史调用没有留存 token 数，
只能按「分析了几餐」粗略估算，本脚本会一并打印，便于对照。
"""

import argparse
import os
import socket
import sys

socket.setdefaulttimeout(20)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_env(path=".env"):
    env = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return env


def main():
    ap = argparse.ArgumentParser(description="LLM token 用量报表")
    ap.add_argument("--days", type=int, default=7, help="每日明细显示最近 N 天（默认 7）")
    args = ap.parse_args()

    env = _load_env()
    url = env.get("TURSO_URL") or os.environ.get("TURSO_URL")
    token = env.get("TURSO_AUTH_TOKEN") or os.environ.get("TURSO_AUTH_TOKEN")
    if not (url and token):
        print("ERROR: .env 缺少 TURSO_URL / TURSO_AUTH_TOKEN")
        sys.exit(1)

    try:
        import libsql as lib
    except ImportError:
        import libsql_experimental as lib

    conn = lib.connect(url, auth_token=token)

    def q(sql, params=()):
        cur = conn.execute(sql, params)
        cols = [c[0] for c in cur.description] if cur.description else []
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    rows = q("SELECT name FROM sqlite_master WHERE type='table' AND name='ai_usage_log'")
    if not rows:
        print("ai_usage_log 表还不存在（尚未在 v20 之后产生过任何调用）。")
        print("提示：跑一次营养分析后即会自动创建并开始记账。")
        return

    def window(days):
        return q(
            """
            SELECT COUNT(*) calls,
                   COALESCE(SUM(input_tokens), 0)  input_tokens,
                   COALESCE(SUM(output_tokens), 0) output_tokens,
                   COALESCE(SUM(input_tokens + output_tokens), 0) total_tokens
            FROM ai_usage_log
            WHERE date(created_at) >= date('now', 'localtime', ?)
            """,
            (f"-{max(0, days - 1)} days",),
        )[0]

    today = q(
        """SELECT COUNT(*) calls,
                  COALESCE(SUM(input_tokens), 0) input_tokens,
                  COALESCE(SUM(output_tokens), 0) output_tokens,
                  COALESCE(SUM(input_tokens + output_tokens), 0) total_tokens
           FROM ai_usage_log WHERE date(created_at) = date('now', 'localtime')"""
    )[0]

    all_time = q(
        """SELECT COUNT(*) calls,
                  COALESCE(SUM(input_tokens), 0) input_tokens,
                  COALESCE(SUM(output_tokens), 0) output_tokens,
                  COALESCE(SUM(input_tokens + output_tokens), 0) total_tokens
           FROM ai_usage_log"""
    )[0]

    def line(label, r):
        print(f"  {label:<10} 调用 {r['calls']:>4} 次 | "
              f"输入 {r['input_tokens']:>9,} | 输出 {r['output_tokens']:>7,} | "
              f"合计 {r['total_tokens']:>9,} tokens")

    print("=" * 72)
    print("LLM 用量（token）· 数据源 ai_usage_log")
    print("=" * 72)
    line("今天", today)
    line("最近 7 天", window(7))
    line("最近 30 天", window(30))
    line("累计", all_time)
    print("\n注意：网关不提供余额接口，剩余额度无法查询；上表只是「已用掉」的量。")

    daily = q(
        """
        SELECT substr(created_at, 1, 10) day,
               COUNT(*) calls,
               SUM(input_tokens + output_tokens) total_tokens,
               SUM(CASE WHEN kind='vision' THEN 1 ELSE 0 END) vision_calls
        FROM ai_usage_log
        WHERE date(created_at) >= date('now', 'localtime', ?)
        GROUP BY day ORDER BY day DESC
        """,
        (f"-{max(0, args.days - 1)} days",),
    )
    if daily:
        print(f"\n每日明细（最近 {args.days} 天）")
        print(f"  {'日期':<12}{'调用':>6}{'合计 tokens':>14}{'其中视觉':>10}")
        for d in daily:
            print(f"  {d['day']:<12}{d['calls']:>6}{d['total_tokens']:>14,}{d['vision_calls']:>10}")

    # 对照：AI 分析过的餐食条数（记账上线前的历史只能看这个）
    meals = q(
        """SELECT substr(ai_analyzed_at, 1, 10) day, COUNT(*) n
           FROM meal_records WHERE ai_analyzed_at IS NOT NULL
           GROUP BY day ORDER BY day DESC LIMIT 7"""
    )
    if meals:
        print("\n对照：按天「已分析餐食」条数（历史无 token 记录，只能看条数）")
        for m in meals:
            print(f"  {m['day']}  {m['n']} 条")

    conn.close()


if __name__ == "__main__":
    main()
