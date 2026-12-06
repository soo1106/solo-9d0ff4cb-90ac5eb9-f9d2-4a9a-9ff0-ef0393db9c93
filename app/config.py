"""运行期配置，全部来自环境变量，带本地演示用默认值。"""
import os


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"{name} 必须为正整数，实际为 {value}")
    return value


# SQLite 数据库文件位置
DB_PATH = os.environ.get("BLOCKPOOL_DB_PATH", "/data/blockpool.db")

# 块池容量上限（块数），进程启动后固定，不提供运行时修改接口
POOL_CAPACITY_BLOCKS = _int_env("BLOCKPOOL_CAPACITY", 64)

# 单块固定字节数；覆盖/新写都必须正好这么大
BLOCK_SIZE_BYTES = _int_env("BLOCK_SIZE", 16)
