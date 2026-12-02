"""PandaData → immutable Raw/Core Parquet → DuckDB 候选研究库。

新代码与 AI 代理请优先通过 `quant_core.data_api` 读取已发布数据，通过 `quant_core.schemas` 查询字段契约。
"""

from . import data_api, schemas

__version__ = "0.2.0"
__all__ = ["__version__", "data_api", "schemas"]
