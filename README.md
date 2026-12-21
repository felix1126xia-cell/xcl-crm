# xcl-crm 意向客户管理系统

Flask + MySQL 的意向客户管理系统，兼作技术支持团队的客户台账与看板。

## 环境（2026-11-23 起生产环境）

- **生产服务器**：`172.16.9.94`（CentOS 8），代码目录 `/opt/xcl-crm`，Python venv `/opt/xcl-crm/venv`
- **服务**：systemd `xcl-crm`（开机自启，失败自动重启），端口 `3090`，firewalld 已放行
- **访问地址**：`http://172.16.9.94:3090/`
- **数据库**：MySQL @ `172.16.9.94:33061`，库 `db_xcl`（另有源库 `db_dshuai`，用于等级/需求同步）
- **旧服务器** `192.168.110.207` 已于 2026-11-23 停用，仅作历史备份，勿再使用

## 仓库与协作

- 仓库地址：`https://github.com/felix1126xia-cell/xcl-crm.git`（main 分支）
- **本仓库为 PRIVATE，内含生产数据库账号密码与服务器 SSH 密码，严禁公开或外传**
- 新成员需由仓库 owner 在 Settings → Collaborators 添加后才可 clone
- 克隆：`git clone https://github.com/felix1126xia-cell/xcl-crm.git`

## 依赖

见 `requirements.txt`。安装：

```bash
python -m venv venv
# Windows: venv\Scripts\activate   Linux: source venv/bin/activate
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

- 服务器运行只需：flask / pymysql / openpyxl / pypinyin
- 本地部署脚本 `tools/deploy.py` 额外需要：paramiko

## 目录结构

```
server/
  app.py            # Flask 后端（连接池 / API / gzip / 拼音搜索 / 部署CRUD）
  index.html        # 数据编辑页（筛选 / 拼音搜索 / 分页 / 悬停预览 / 跟进弹窗 / 部署弹窗）
  log.html          # 修改流水页（吸底分页）
  dashboard.html    # 看板页（当周变化 / 阶段分布 / 样机转化失败分析）
  weekly_change.py  # 看板当周变化计算模块
  sample_fail.py    # 样机转化失败原因关键词归类
  snapshot.py       # 每日/每周基准快照（cron，幂等 INSERT IGNORE）
  sync_grade.py     # 从 db_dshuai.沟通记录 同步客户等级/需求（手动按钮 + 定时）
tools/
  deploy.py         # 部署脚本：上传 server/ 到 94 + 备份 + 重启 + 健康检查 + git 提交
  deploy_9494.py    # 初次装机脚本（历史）
  sync_apply.py     # 桌面 Excel -> 数据库全量同步（历史）
  sync_diff.py      # Excel 与数据库差异比对（历史）
  migrate_follows*.py  # 跟进记录结构化迁移（历史脚本）
```

## 部署流程（改动 server/ 后必走）

```bash
# 1. 修改 server/ 下的文件
# 2. 本地语法校验
python -m py_compile server/app.py
# 3. 部署（自动备份线上 -> 上传 -> 重启 -> 健康检查 -> git commit/push）
python tools/deploy.py
# 只部署单个文件：python tools/deploy.py app.py
```

`tools/deploy.py` 会完成：线上文件备份（`.bak-deployYYYYMMDD`）、sftp 上传到 `/opt/xcl-crm`、通过 sudo systemctl 重启 `xcl-crm`、接口健康检查。push 走 Clash 代理 `http://127.0.0.1:7890`，代理未开时 push 会失败但线上已更新，可稍后补推。

## 定时任务

部署在 94 服务器 opcrmuser 的 crontab（非 systemd timer）：

- 每日 23:30：日快照
- 每周一 08:30：周快照
- 客户等级/需求同步：每日 08:30（WorkBuddy automation 任务，调用 `sync_grade.py`）

看板基准快照规则：周一取上周一快照，周二~周日取本周一快照。

## 运维要点

- **时区**：MySQL 服务器系统时区为 EST（UTC-5），所有数据库连接必须 `init_command="SET time_zone='+08:00'"` 固定为北京时间。切勿用未设时区的连接写 `NOW()`，否则流水时间慢 13 小时。
- **连接池**：含闲置回收（>240s 重建）与读写超时（15s），防止防火墙掐空闲连接导致线程挂死。
- **校验规则**：客户培训阶段改为 05（样机转化失败）时，转化失败原因必填；样机数量填 0 自动清空。
- **逐列 PATCH 顺序**：改到 05 时"原因先于状态"提交；离开 05 时"状态先于原因"提交（前端已按新状态动态排序）。
- **SELinux**：Enforcing 模式，服务程序必须放 `/opt`，不能放 `/home`（否则 203/EXEC）。

## 接口

- `/api/customers`：客户列表（支持中文/全拼/首字母搜索）
- `/api/customers/<id>/deploys`、`/api/deploys/<id>`：部署信息 CRUD
- `/api/sync-grade`：手动同步等级/需求
- `/api/weekly-change`：看板当周变化
- `/api/sample-fail`：样机转化失败分析
- `/api/export`：导出 Excel

## 安全提示

`server/app.py`、`server/sync_grade.py`、`server/snapshot.py` 及 `tools/deploy.py` 内含生产数据库账号密码与服务器 SSH 密码。**本仓库必须保持 private**，交接给新维护者即等于授予生产库与服务器的完整访问权，请确认信任关系。
