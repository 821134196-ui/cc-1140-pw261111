# deployc — 部署配置编译器

一个只依赖 Python 标准库的部署配置编译器。它解决三个具体问题：

1. **基础模板把一个字段拆成两个**，而不同环境对旧字段做了不同的处理（测试环境删掉、生产环境锁定）时，能合并这些改动，并**指明冲突及实际来源**（哪个文件、第几行第几列、哪个层、做了什么操作）。
2. **发布到一半回退**后，用**原产物编号**可以**确定性地重新渲染旧配置**——产物内嵌了完整输入快照，重渲染不读取线上文件，SHA-256 与当初发布时逐字节一致。
3. **直接重套环境覆盖**与**三方合并**处理**同一组输入**，结果可比较、可证明等价；并用**部署端回读**证明**预览里的配置与实际生效的版本相同**（配置哈希由部署端自己从存储的文档重算）。

```
python3 -m deployc --help          # 所有命令
python3 -m unittest discover -s tests   # 61 个测试
python3 scripts/demo.py            # 端到端演示（含真实 HTTP 部署端）
```

---

## 1. 输入模型

| 层 | 文件 | 说明 |
|---|---|---|
| 基础模板 | `examples/templates/base-v2.yaml` | 当前模板；可含 `splits:` 声明 |
| 基线模板 | `examples/templates/base-v1.yaml` | 环境上次渲染时的模板快照（三方合并的 base） |
| 环境覆盖 | `examples/envs/test.yaml`、`prod.yaml` | `set:` / `delete:` / `lock:` |

覆盖文件语法：

```yaml
name: prod            # 可选，默认取文件名
set:
  app.replicas: 4     # 设置叶子
delete:
  db.dsn: 已迁移到 db.host/db.name   # 删除叶子（也可写 `- db.dsn` 列表形式）
lock:
  db.dsn: "postgres://..."          # 锁定：不可被后续层修改/删除/拆分掉
```

每个条目都记录 `文件:行:列`。

模板迁移声明：

```yaml
splits:
  db.dsn:                     # 旧叶子路径
    into:                     # 拆成这些新叶子
      db.host: {from: host}   # value/host/port/path/query/scheme/userinfo...
      db.name: {from: path}
    drop: true                # 拆分后删除旧字段
```

## 2. 冲突与“实际来源”

`explain` / `render` / `--json explain` 都会给出每个冲突的**双方来源**与**决议**：

```
[error] db.dsn (lock_vs_split)
  overlay:prod pins 'db.dsn' = 'postgres://app:s3cret@db.internal:5432/orders',
  but the new template removes that field (split into db.host, db.name);
  that value maps to db.host='db.internal', db.name='orders'
  - overlay:prod lock @ examples/envs/prod.yaml:10:3 = 'postgres://...'
  - template split @ examples/templates/base-v2.yaml:20:3
  => winner: env (policy:env-wins: overlay entry kept; the template change is dropped for this path)
```

冲突类型：

| kind | 严重级别 | 含义 |
|---|---|---|
| `delete_vs_split` | notice | 覆盖删除旧字段，模板同时把它拆分掉——两边都移除，一致 |
| `lock_vs_split` | error | 覆盖锁定旧字段，但模板把它拆走了 |
| `set_vs_split` | error | 覆盖设置旧字段，但模板里已无此路径 |
| `split_target_vs_set` | notice | 覆盖设置的目标路径与拆分产物重合（覆盖值优先） |
| `stale_overlay` | error | 覆盖触碰的路径在新模板中已不存在（相对基线而言） |
| `delete_vs_lock` | error | 同一环境里一处删除、另一处锁定 |
| `lock_vs_change` | error | 锁定值会被后续 set 或模板变更改写 |

**策略**（`--policy`）：

- `strict`（默认）：有任何 `error` 即失败，退出码 **2**；`notice` 不阻断。
- `env-wins`：环境覆盖赢，决议写入冲突报告（`resolution.winner = env`）。
- `template-wins`：模板形状赢，过期的覆盖条目被丢弃并记录。

`--json` 输出里每个冲突都带 `sides[]`（`role`、`file`、`line`、`col`、`op`、`value`）和可选的 `resolution`。

## 3. 两种策略，同一组输入

`compare` 对**同一组输入**分别执行：

- `direct`：先把新模板（含拆分）渲染好，再按文档顺序**直接重套**每一条环境覆盖；
- `merge`：真正的三方合并——构造 base 渲染、新模板渲染、环境自身视图（base + 覆盖）三份快照，按路径逐条选择，并与 `direct` 共用同一套冲突分类与策略决议表。

```
python3 -m deployc compare --template examples/templates/base-v2.yaml \
  --base examples/templates/base-v1.yaml --env-file examples/envs/prod.yaml
# policy strict:       EQUIVALENT  direct sha256 ...  merge sha256 ...
# policy env-wins:     EQUIVALENT  ...
# policy template-wins EQUIVALENT  ...
# RESULT: both strategies agree on the same inputs
```

比较结果包含 `equivalent`、`tree_diff`、`conflict_diff`。测试与 demo 都断言：两种策略在相同输入下**有效配置逐字节一致、冲突集合一致**。

## 4. 产物、回退与确定性

`publish` 在 `<ledger>/artifacts/` 下写入不可变记录（`O_EXCL`，禁止覆盖）：

- 单调编号 `A0001`、`A0002`…（`A0001`/`1`/`0001` 等价，CLI 都接受）
- 规范化 JSON 配置 + `config_sha256`（`sort_keys`、紧凑分隔符，UTF-8）
- **完整输入快照**：模板/基线/覆盖的原文与各自的 SHA-256
- 冲突报告、每条有效叶子的来源（provenance）

`re-render A0001` 只用产物内嵌快照重建配置，**不读取线上文件**：

```
recorded sha256   fae3b2eb...
recomputed sha256 fae3b2eb...
RESULT: byte-identical
```

测试覆盖：发布后修改甚至删除源模板/覆盖文件，`re-render` 仍得到同一 SHA；篡改产物 JSON/快照会被完整性校验拒绝（退出码 2）。

发布生命周期：`pending → deploying → deployed`，失败走 `failed`，回退走 `rolled_back`（非法转移被拒绝）。账本用 `fcntl` 加锁，计数器持久化。

### 发布到一半回退

```
python3 -m deployc rollback --env prod --artifact A0001 --target http://127.0.0.1:8420
```

- 用**原产物编号**找到原始配置，先 `re_render()` 自检 SHA 一致，才允许回退；
- 生成新的 rollback release，记录 `rollback_of`；
- 被取代的 release 标记为 `rolled_back`；
- 若指定 `--release`，只允许回退到 `deployed` 状态的历史 release。

## 5. 部署端回读证明

`python3 -m deployc.server --port 8420 --state state.json` 启动一个标准库 HTTP 部署端：

| 端点 | 作用 |
|---|---|
| `GET /v1/health` | 健康检查 |
| `POST /v1/deploy` | 部署；可带 `expected_sha256`，**哈希不符直接拒绝**（409） |
| `GET /v1/envs/<env>` | 回读：返回存储配置，并由服务端**重新计算** SHA |
| `GET /v1/envs` / `GET /v1/history/<env>` | 环境列表 / 部署历史 |

关键点：回读的哈希是部署端从**自己存储的文档**重算出来的，而不是回显客户端声称的值；客户端 `verify` 还会从返回的配置**再独立算一次**，并逐路径 diff。

```
python3 -m deployc deploy A0001 --target http://127.0.0.1:8420
python3 -m deployc verify --env prod --target http://127.0.0.1:8420
#   preview  sha256 fae3...
#   deployed sha256 fae3...
#   readback sha256 fae3...  (target-recomputed fae3...)
#   RESULT: preview and effective config are IDENTICAL
```

任一环节被篡改（例如部署端里的配置被改成 `app.replicas: 99`），`verify` 退出码 **4**，并给出 `{path, kind, left, right}` 差异。

## 6. 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 意外内部错误 |
| 2 | 输入错误 / strict 策略冲突 / 账本不一致 |
| 4 | 回读校验失败（预览与生效不一致） |
| 5 | 部署端拒绝或不可达 |

## 7. 命令速查

```
deployc render   --template T [--base B] [--env-file E]... [--policy P] [-o OUT]
deployc explain  ...                       # 冲突 + 来源 + 每条叶子的 provenance
deployc compare  ... [--policies P...]     # direct vs merge 等价性证明
deployc publish  ...                       # 生成产物
deployc artifacts | show A0001 | re-render A0001 [-o OUT]
deployc deploy   A0001 --target URL [--env E] [--dry-run]
deployc rollback --env E (--release R | --artifact A) --target URL
deployc verify   --env E [--release R] --target URL
deployc releases [--env E] | effective --env E
```

全局：`--ledger DIR`（默认 `$DEPLOYC_LEDGER` 或 `.deployc`）、`--json`、`--quiet`。

## 8. 目录结构

```
deployc/
  miniyaml.py   位置感知的 YAML 子集解析（每个键/条目记录行列）
  paths.py      点分路径、转义、flatten/unflatten
  model.py      来源(Prov)、规范化 JSON、SHA-256、树 diff
  template.py   splits 声明解析与展开
  overlay.py    set/delete/lock 解析，逐条来源
  merge.py      冲突分类 + 策略决议 + direct / 三方合并 + compare
  render.py     输入装载、快照、渲染入口
  store.py      产物/发布账本、确定性重渲染、回退记录
  target.py     部署端客户端 + 回读校验
  server.py     标准库 HTTP 部署端（服务端重算哈希）
  cli.py / __main__.py
examples/       基础模板 v1/v2、测试/生产覆盖
scripts/demo.py 端到端演示
tests/          unittest（61 个）
```
