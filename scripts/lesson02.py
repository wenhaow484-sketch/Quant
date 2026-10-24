"""原 lesson02：教学 SQL 只在内存执行，不接触现有库。"""

import duckdb


def main():
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE daily_price(stock_code VARCHAR, trade_date DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT, amount DOUBLE)")
        con.execute("INSERT INTO daily_price VALUES ('000001.SZ', '2026-10-15', 12.00, 12.50, 11.90, 12.20, 1000000, 12200000), ('000001.SZ', '2026-10-16', 12.20, 12.80, 12.10, 12.50, 1300000, 16250000), ('600000.SH', '2026-10-15', 10.00, 10.30, 9.90, 10.20, 800000, 8160000)")
        print("内存教学数据（合成示例，非真实行情）:")
        print(con.execute("SELECT * FROM daily_price").df().to_string(index=False))


if __name__ == "__main__":
    main()
