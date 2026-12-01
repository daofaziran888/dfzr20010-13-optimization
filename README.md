# 体育赛事编排调度服务

赛程主管、裁判组和代表队通过调度服务管理比赛项目、场次编排、成绩录入和排名计算，确保每个赛项的赛程不冲突、成绩可溯源。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 转播改期通知：批量发放与分台送达清单

一场转播的多个转播平台按同一场次组成投递批次，每次整批续办开出新的改期轮次，旧轮通知与回执原样保留：

```sh
# 一次提交多个平台，按场次批量发放
curl -X POST http://127.0.0.1:8000/api/dispatch/batches -H 'Content-Type: application/json' -d '{
  "reference":"RADIO-017","match_name":"男子100米决赛","match_time":"2026-09-05 14:00",
  "targets":[{"platform":"平台甲","recipient":"甲收件人"},{"platform":"平台乙","recipient":"乙收件人"}]}'
# 按批次/平台领取（也可用旧的 {"worker": ...} 从整队列领取最早一条）
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' \
  -d '{"worker":"node-b","batch_id":1,"platform":"平台乙"}'
# 通知送达回执（只固定当时的比赛、改期轮次和平台，重复回执幂等）
curl -X POST http://127.0.0.1:8000/api/dispatch/notices/2/ack -H 'Content-Type: application/json' -d '{"token":"..."}'
# 比赛时间更正：整批续办，为整组平台开出新轮次
curl -X POST http://127.0.0.1:8000/api/dispatch/batches/1/renew -H 'Content-Type: application/json' \
  -d '{"new_match_time":"2026-09-05 15:00"}'
# 分台送达清单：逐平台逐轮次核对领取/送达/布线，可用 ?round= 按轮次重新核对
curl http://127.0.0.1:8000/api/dispatch/batches/1
# 转播协调凭当前有效轮次且已送达的通知登记实际布线时间
curl -X POST http://127.0.0.1:8000/api/dispatch/notices/4/wiring -H 'Content-Type: application/json' \
  -d '{"wired_at":"2026-09-05 14:50"}'
```

规则要点：

- 一份送达回执只覆盖当时的比赛、改期轮次和平台；旧回执晚到仍归回其轮次，但不能代该平台确认从未收到的布线时间。
- 实际布线时间只能凭**当前有效轮次**且**已回执送达**的通知登记，旧轮通知登记返回 HTTP 409。
- 同一通知的回执幂等，已确认的平台不会为同份通知再次记账；租约失效后按原编号补领，编号不变。
- 旧的 `/api/dispatch/jobs`、`/api/dispatch/claim`、`/api/dispatch/jobs/{id}/ack` 契约保持不变，旧版 `deliveries` 表首次访问时自动迁移。
