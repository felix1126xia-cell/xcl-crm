# -*- coding: utf-8 -*-
"""部署意向客户系统到 172.16.9.94（opcrmuser）
用法: python tools/deploy_9494.py
"""
import sys, time, os
import paramiko

HOST, USER, PWD = "172.16.9.94", "opcrmuser", "xchengtech"
REMOTE_DIR = "/opt/xcl-crm"
FILES = ["app.py", "index.html", "log.html", "dashboard.html",
         "weekly_change.py", "snapshot.py", "sample_fail.py"]
SUDO = f"echo {PWD} | sudo -S -p '' sh -c "

def main():
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    print("[1/6] 连接 ...")
    c.connect(HOST, username=USER, password=PWD, timeout=15,
              allow_agent=False, look_for_keys=False)

    def run(cmd, t=600, show=True):
        _, out, err = c.exec_command(cmd, timeout=t)
        rc = out.channel.recv_exit_status()
        o, e = out.read().decode().strip(), err.read().decode().strip()
        if show:
            print(f"  $ {cmd[:80]}\n    rc={rc} {o[:300]}" + (f" | err: {e[:300]}" if e and rc else ""))
        return rc, o, e

    print("[2/6] 准备目录并上传文件 ...")
    run(SUDO + f"'mkdir -p {REMOTE_DIR} && chown {USER}:{USER} {REMOTE_DIR}'")
    sftp = c.open_sftp()
    local_dir = os.path.join(os.path.dirname(__file__), "..", "server")
    for f in FILES:
        sftp.put(os.path.join(local_dir, f), f"{REMOTE_DIR}/{f}")
        print(f"    {f}")
    sftp.close()

    print("[3/6] 创建 venv 并安装依赖 ...")
    rc, o, _ = run(f"test -x {REMOTE_DIR}/venv/bin/python && echo yes || echo no")
    if o != "yes":
        run(f"/usr/bin/python3.9 -m venv {REMOTE_DIR}/venv")
    rc, _, e = run(f"{REMOTE_DIR}/venv/bin/pip install -q -i https://pypi.tuna.tsinghua.edu.cn/simple "
                   f"'flask>=2.3' pymysql", t=600)
    if rc:
        print("pip 安装失败:", e); sys.exit(1)
    run(f"{REMOTE_DIR}/venv/bin/python -c 'import flask,pymysql;print(\"deps_ok\", flask.__version__)'")

    print("[4/6] 配置 systemd 服务 ...")
    unit = f"""[Unit]
Description=xcl-crm (意向客户管理系统)
After=network.target mysqld.service

[Service]
Type=simple
User={USER}
WorkingDirectory={REMOTE_DIR}
ExecStart={REMOTE_DIR}/venv/bin/python {REMOTE_DIR}/app.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
"""
    sftp = c.open_sftp()
    with sftp.open("/tmp/xcl-crm.service", "w") as f:
        f.write(unit)
    sftp.close()
    run(SUDO + "'cp /tmp/xcl-crm.service /etc/systemd/system/xcl-crm.service && "
               "chmod 644 /etc/systemd/system/xcl-crm.service && "
               "systemctl daemon-reload && systemctl enable xcl-crm && systemctl restart xcl-crm'")

    print("[5/6] 放行防火墙端口 3090 ...")
    _, o, _ = run(SUDO + "'firewall-cmd --state'", t=30)
    if o.strip() == "running":
        run(SUDO + "'firewall-cmd --permanent --add-port=3090/tcp && firewall-cmd --reload'")
    else:
        print("  firewalld 未运行，跳过")

    print("[6/6] 健康检查 ...")
    time.sleep(4)
    run("systemctl is-active xcl-crm; curl -s -o /dev/null -w 'http_code=%{http_code}\\n' http://127.0.0.1:3090/api/customers?page=1", t=60)
    c.close()
    print("\n完成: http://172.16.9.94:3090/")

if __name__ == "__main__":
    main()
