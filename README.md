# 共享出口 NAT 端口承诺与会话排水庭

离线模拟多租户共享出口网关的端口块承诺、连接五元组映射和网关换代。端口块有租户份额与网关代际；旧会话在网关围栏后继续排水，直到 FIN 等待期结束才释放端口。新网关的准入会检查旧网关尚未关闭的映射，不能同时分配同一个公网地址、端口和协议。

Python 3.11+ 标准库与 SQLite，无真实网关、CNI、DNS 或外部账号。运行：

```bash
python -m cloudcourt demo --db demo.sqlite
python -m cloudcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

三个独立入口为 `pool`、`session`、`handoff`，各有 normal/failure JSON fixture。例如 `python -m cloudcourt pool --db state.sqlite --fixture fixtures/pool-normal.json`。`fixtures/path.json` 演示围栏、排水、释放和新网关同端口复用。事件 ID 重试幂等、异内容拒绝；SQLite IMMEDIATE 事务防止部分写入。`report` 可以查看持久化事件与裁决。

`python -m cloudcourt thaw --db state.sqlite --fixture fixtures/thaw-auto.json` 用 `op:"restore"` 从已落库的围栏清单和实时块状态自动推导恢复方案，无需手填 `block_status`：已归还的块保持 `released`，未到期的原块按围栏前合同类型恢复，已到期的借块保持 `draining`。撤销与原 plan 的提升权在同一事务内收回。`python -B -m cloudcourt.thaw_audit --output thaw-runs` 在隔离库中对比自动恢复、手填撤销、继续更换与各类反证。
