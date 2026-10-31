"""月度范围与已验证容量包络；与特定采集月份及网络授权分离。"""
import calendar
import re

import pandas as pd


def month_period(year, month=None):
    if month is None:
        if not isinstance(year,str) or not re.fullmatch(r'\d{4}-\d{2}',year):
            raise ValueError('月份必须为YYYY-MM')
        year,month=map(int,year.split('-'))
    if type(year) is not int or type(month) is not int or not 1<=year<=9999 or not 1<=month<=12:
        raise ValueError('非法年月')
    return f'{year:04d}-{month:02d}'


def month_bounds(period):
    period=month_period(period)
    year,month=map(int,period.split('-'))
    return period.replace('-','')+'01',period.replace('-','')+str(calendar.monthrange(year,month)[1])


def is_market_plan(plan):
    return (plan or {}).get('kind') in ('market_month_bootstrap_v1','market_month_prices_v1')


def market_days(calendar_days,period):
    start,end=month_bounds(period)
    days=pd.DatetimeIndex(pd.to_datetime(calendar_days))
    if days.has_duplicates or days.hasnans or not days.is_monotonic_increasing:
        raise ValueError('市场日历必须唯一递增')
    return days[(days>=pd.Timestamp(start)) & (days<=pd.Timestamp(end))]
