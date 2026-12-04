> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# grid_dispatch_rag — 配网倒闸规程对话检索后端服务

面向供电所配网运行值班员的多轮倒闸操作规程检索与依据生成服务。基于 Python 3.11 纯标准库构建，提供变电站分级权限矩阵、规程修订版本库与生效时间窗校验、多轮指代消解、前置权限过滤多路召回、历史引用版本/权限失效主动重检、温度缩放置信度校准与 OOD 拒识，以及 SQLite WAL 审计台账持久化。

## 运行特性

- **零第三方依赖**：仅依赖 Python 3.11 标准库（`sqlite3`、`http.server`、`argparse`、`unittest` 等），无需联网安装依赖包。
- **前置权限过滤**：在多路召回评分前先依据变电站分级 ACL 矩阵裁决操作员可见范围，防止未授权受控规程进入候选池。
- **版本与权限失效自动重检**：当规程升版、作废、授权撤销或检索配置哈希变化时，自动作废会话历史旧引用并触发重检。
- **证据锚点与拒识门控**：每条操作依据附带规程编码、版本号、条款号与精确原文字符区间；分布外输入与无依据查询显式拒答。

## 目录结构

- `src/grid_dispatch_rag/`：核心源码包与 7 个独立业务子包
- `configs/`：`retrieval_policy.json` 与 `substation_catalog.json`
- `sample_data/`：变电站权限矩阵、规程版本、多轮对话及异常对抗样例
- `tests/`：7 个子模块独立单元测试与端到端工作流测试
- `docs/`：`DEPTH.md` 与 `SPEC.md`

## 快速开始

### 1. 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 正常多轮问答与升版重检演练

```bash
PYTHONPATH=src python3 -m grid_dispatch_rag demo-normal
```

### 3. 运行 CLI 脏数据与异常对抗演练

```bash
PYTHONPATH=src python3 -m grid_dispatch_rag demo-dirty
```

### 4. 启动纯标准库 HTTP API 服务

```bash
PYTHONPATH=src python3 -m grid_dispatch_rag serve --host 0.0.0.0 --port 8000
```

容器部署通过 `compose.yaml` 将容器内 `8000` 端口映射到宿主机 `18337` 端口，健康检查端点为 `GET /healthz`，路由清单为 `GET /routes`。
