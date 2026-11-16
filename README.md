# xcl-crm 意向客户管理系统

Flask + MySQL 的意向客户管理系统，部署于 192.168.110.207（Ubuntu，systemd 服务 `xcl-crm.service`，端口 3090），数据库 MySQL 8.4 @172.16.9.94:33061/db_xcl。

## 目录结构

```
server/
  app.py            # Flask 后端（连接池 / API / gzip）
  index.html        # 数据编辑页（筛选 / 分页 / 悬停预览 / 跟进弹窗）
  log.html          # 修改流水页
  dashboard.html    # 看板页（当周变化 / 统计）
  weekly_change.py  # 看板当周变化计算模块
  snapshot.py       # 每日/每周基准快照（cron，幂等 INSERT IGNORE）
tools/
  deploy.py         # 部署脚本：上传 server/ 到服务器 + 备份 + 重启 + 健康检查
  sync_apply.py     # 桌面 Excel -> 数据库全量同步
  sync_diff.py      # Excel 与数据库差异比对
  migrate_follows*.py  # 跟进记录结构化迁移（历史脚本）
  conn_test.py / dbcheck.py  # 连通性 / 数据库诊断
```

## 部署流程（改动后必走）

```bash
# 1. 修改 server/ 下的文件
# 2. 本地校验
python -m py_compile server/app.py
# 3. 部署（自动备份线上 -> 上传 -> 重启 -> 健康检查）
python tools/deploy.py
```

`tools/deploy.py` 会同时完成：线上文件备份（.bak-日期）、sftp 上传、`pkill -f 'xcl-crm/app.py'` 重启（systemd 自动拉起）、接口健康检查。服务重启后需等待约 5 秒。

## 运维要点

- 重启方式：无 sudo 权限，用 `pkill -f 'xcl-crm/app.py'`，systemd 自动拉起。
- MySQL 时区为 EDT（UTC-4），应用连接已用 `SET time_zone='+08:00'` 纠正；直连数据库写 SQL 时勿用 `NOW()` 做当天口径。
- 连接池含闲置回收（>240s 重建）与读写超时（15s），防止防火墙掐空闲连接导致线程挂死。
- 线上每次部署前自动备份为 `*.bak-deployYYYYMMDD`；历史备份保留在服务器目录。

## 接口文档

桌面《意向客户总表_接口文档_v1.2.md》为当前版本（含 updated 更新时间筛选、跟进记录接口）。

## 安全提示

`server/app.py` 与 `server/snapshot.py` 内含数据库账号密码（内网 MySQL），**本仓库必须保持 private**。
