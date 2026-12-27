# Ontexus v0.3.0 (prerelease draft)

Proposed GitHub release from dev after merging into master. The tag identifies the platform release. The SDK and application packages keep their own versions.

## English

**Upgrade warning.** Migration `0053_source_access_grants` quarantines existing connections and file datasets. Dependent pipelines can disappear from users’ views until an administrator claims the sources and owners grant access. Migration `0054_strip_inline_credentials` permanently removes credentials from legacy MongoDB and REST pipeline nodes. Downgrading cannot restore them.

Before upgrading from v0.2.1, back up the database, identify source owners and prepare replacement Connections for legacy nodes. Check for duplicate dataset version numbers (migration `0055` stops on duplicates) and confirm PostgreSQL can install `pg_trgm` for `0057`. During a maintenance window, run `alembic upgrade head` from `backend/`. **After migration**, run `python scripts/source_access_dry_run.py --database-url "$DATABASE_URL"` to inventory affected sources. Then claim sources in Data Management, grant access and verify affected pipelines with a regular user account.

- Owners can grant read or manage access to users and roles. Administrators also need explicit access to read sources.
- Agents can rank matching ontology instances and trace records back to their sources.
- The [matched comparison](./README.md#ontexus-and-evoontology-on-matched-test-cases) includes scores for BIRD Mini-Dev, InsightBench and DDR-Bench. Ontexus led by 6.93 points in weighted BIRD execution accuracy on 200 distinct questions. The comparison covers subsets and different tool configurations.

## 中文

**升级提醒。** 迁移 `0053_source_access_grants` 会隔离已有连接和文件数据集。管理员认领来源、负责人授权之前，用户可能看不到依赖这些来源的流水线。迁移 `0054_strip_inline_credentials` 会永久删除旧版 MongoDB 和 REST 流水线节点中的内嵌凭据，降级也无法恢复。

从 v0.2.1 升级前，请备份数据库、确认来源负责人，并为旧节点准备替代连接。检查同一数据集是否存在重复版本号（如有，迁移 `0055` 会停止），并确认 PostgreSQL 可为迁移 `0057` 安装 `pg_trgm`。在维护窗口内进入 `backend/` 执行 `alembic upgrade head`。**迁移完成后**，运行 `python scripts/source_access_dry_run.py --database-url "$DATABASE_URL"` 盘点受影响的来源。随后在「数据管理」中认领来源并授权，再用普通用户账号验证相关流水线。

- 负责人可以向用户或角色授予读取或管理权限。管理员也需要显式授权才能读取来源。
- 智能体可按相关性对本体实例排序，并追溯记录来源。
- [同题对比](./README_zh.md#ontexus-与-evoontology-同题对比)覆盖 BIRD Mini-Dev、InsightBench 和 DDR-Bench。在 BIRD 的 200 道不同题目上，Ontexus 的加权执行准确率领先 6.93 个百分点。各基准只测了部分样本，双方可用工具也有差异。
