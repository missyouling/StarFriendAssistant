"""sfa-web 服务端包。

隔离保证：本包不修改仓库根目录的任何文件，只通过 `adapter.core` 只读加载
`farm.py` / `page_positions.py` 等纯业务模块。
"""

__version__ = "0.1.0"