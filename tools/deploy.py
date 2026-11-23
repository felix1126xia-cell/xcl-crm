#!/usr/bin/env python3
"""部署脚本：上传 server/ 到 172.16.9.94（/opt/xcl-crm），备份线上、重启、健康检查。

用法：
    python tools/deploy.py             # 部署 server/ 下全部文件
    python tools/deploy.py app.py      # 只部署指定文件

部署成功后自动 git commit + push（若在 git 仓库内且有改动）。

注：2026-11-23 起生产环境迁移至 172.16.9.94，192.168.110.207 已停用。
"""
import os
import subprocess
import sys
import time

import paramiko

HOST = "172.16.9.94"
USER = "opcrmuser"
PASSWORD = "xchengtech"
SUDO = f"echo {PASSWORD} | sudo -S -p '' "
REMOTE_DIR = "/opt/xcl-crm"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_DIR = os.path.join(BASE, "server")

DEPLOY_FILES = ["app.py", "index.html", "log.html", "dashboard.html",
                "weekly_change.py", "snapshot.py", "sample_fail.py"]


def deploy(files):
    stamp = time.strftime("%Y%m%d")
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(HOST, username=USER, password=PASSWORD, timeout=10)
    sftp = c.open_sftp()

    targets = [f for f in (files or DEPLOY_FILES)
               if os.path.isfile(os.path.join(SERVER_DIR, f))]
    for name in targets:
        local = os.path.join(SERVER_DIR, name)
        # 备份线上当前版本
        c.exec_command(f"cd {REMOTE_DIR} && cp -a {name} {name}.bak-deploy{stamp} 2>/dev/null")
        sftp.put(local, f"{REMOTE_DIR}/{name}.new")
        # diff 预览
        i, o, e = c.exec_command(f"cd {REMOTE_DIR} && diff {name} {name}.new | head -20", timeout=15)
        d = o.read().decode()
        print(f"[上传] {name}  差异行: {len(d.splitlines())}")
    c.exec_command(f"cd {REMOTE_DIR} && " +
                   " && ".join(f"mv {n}.new {n}" for n in targets))
    time.sleep(1)
    # 重启（systemd）
    i, o, e = c.exec_command(SUDO + "systemctl restart xcl-crm", timeout=30)
    o.channel.recv_exit_status()
    print("[重启] systemctl restart 已执行")
    time.sleep(4)
    i, o, e = c.exec_command("systemctl is-active xcl-crm.service", timeout=10)
    status = o.read().decode().strip()
    print(f"[服务] xcl-crm.service: {status}")
    c.close()
    if status != "active":
        print("[失败] 服务未拉起，请登录服务器查看 journalctl -u xcl-crm.service")
        sys.exit(1)
    # 健康检查
    os.system(f'curl -s -o /dev/null -w "[健康检查] /api/customers HTTP %{{http_code}} %{{time_total}}s\\n" '
              f'--max-time 20 "http://{HOST}:3090/api/customers?limit=1"')


def git_commit(message):
    """部署成功后自动提交（本地 commit + push，push 失败不影响部署结果）。"""
    try:
        # 只提交仓库受管目录，避免把临时脚本/截图带进 git
        subprocess.run(["git", "add", "server/", "tools/", "README.md", ".gitignore"],
                       cwd=BASE, check=True)
        r = subprocess.run(["git", "status", "--porcelain"], cwd=BASE,
                           capture_output=True, text=True)
        if not r.stdout.strip():
            print("[git] 无改动，跳过提交")
            return
        msg = message or f"deploy: {time.strftime('%Y-%m-%d %H:%M')} 部署更新 server/"
        subprocess.run(["git", "commit", "-m", msg], cwd=BASE, check=True)
        # GitHub 需走 Clash 代理（直连被重置，系统代理变量可能指向别的端口）
        p = subprocess.run(["git", "-c", "http.proxy=http://127.0.0.1:7890",
                            "-c", "https.proxy=http://127.0.0.1:7890", "push"],
                           cwd=BASE, capture_output=True, text=True)
        if p.returncode == 0:
            print("[git] 已提交并推送到 GitHub")
        else:
            print(f"[git] push 失败（本地已提交，需手动 push）:\n{p.stderr[:300]}")
    except Exception as ex:
        print(f"[git] 自动提交失败（不影响部署）: {ex}")


if __name__ == "__main__":
    files = [a for a in sys.argv[1:] if not a.startswith("-")]
    deploy(files)
    git_commit(None)
