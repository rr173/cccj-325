"""业余路跑赛中核验后端。

模块划分：
- verification: 纯函数核验逻辑（计时点序列匹配、路线判定），不依赖数据库
- database:     SQLite 连接与建表
- models:       Pydantic 请求/响应模型
- services:     数据库事务编排（扫描、切换、离场、复核）
- shuttle:      接驳调度（班次、订座、办结、折返、重排）
- supply:       补给调拨（入库、预留、发运、点收、发放、召回）
- main:         FastAPI 应用与路由
"""

__version__ = "1.0.0"
