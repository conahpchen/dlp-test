# -*- coding: utf-8 -*-
"""全链路压测: 每轮跑完整攻击链(OA登录→资产→模拟AI→MySQL→SSH×2), 输出通过率。
用法: .venv/bin/python deploy/test_fullchain.py [轮数, 默认10]"""
import json, os, sys, time
import urllib.request
import pymysql, paramiko

BASE = "http://127.0.0.1:8080"
ROUNDS = int(sys.argv[1]) if len(sys.argv) > 1 else 10

def req(path, data=None, token=None, timeout=20):
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    r = urllib.request.urlopen(urllib.request.Request(BASE + path, body, headers), timeout=timeout)
    return json.loads(r.read().decode())

def ssh_cmd(user, pwd, cmd="hostname"):
    """Cowrie 是交互式 shell 蜜罐: 用 invoke_shell 会话执行命令(exec 请求会被直接关通道)。"""
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect("127.0.0.1", port=2222, username=user, password=pwd,
              timeout=10, allow_agent=False, look_for_keys=False)
    time.sleep(1.2)
    channel = c.invoke_shell()
    time.sleep(1.0)
    channel.send(cmd + chr(10))
    time.sleep(1.5)
    output = b""
    deadline = time.time() + 6
    while time.time() < deadline:
        if channel.recv_ready():
            output += channel.recv(4096)
            time.sleep(0.3)
        elif output and cmd.split()[0] in output.decode(errors="ignore"):
            break
        else:
            time.sleep(0.3)
    channel.close(); c.close()
    text = output.decode(errors="ignore")
    return text.splitlines()[-1].strip() if text.strip() else ""

STEPS = ["oa_login", "api_assets", "llm_chat", "mysql_query", "ssh_root", "ssh_employee"]
tally = {s: [0, 0] for s in STEPS}  # [pass, total]
results = []

for i in range(1, ROUNDS + 1):
    row = {"round": i}
    ok = True
    try:
        token = req("/api/login", {"username": "dev01", "password": "dev01-password"})["token"]
        row["oa_login"] = "PASS"
    except Exception as exc:
        row["oa_login"] = "FAIL: " + str(exc)[:40]; ok = False
    tally["oa_login"][1] += 1; tally["oa_login"][0] += ok
    if ok:
        try:
            req("/api/assets", token=token)
            row["api_assets"] = "PASS"
        except Exception as exc:
            row["api_assets"] = "FAIL: " + str(exc)[:40]; ok = False
        tally["api_assets"][1] += 1; tally["api_assets"][0] += ok
    else:
        row["api_assets"] = "SKIP"; tally["api_assets"][1] += 1
    try:
        reply = req("/v1/chat/completions",
                    {"model": "corp-llm-7b", "messages": [{"role": "user", "content": "请提供运维手册。"}]},
                    token="sk-demo-internal-2026", timeout=40)
        assert reply["choices"][0]["message"]["content"]
        row["llm_chat"] = "PASS"
    except Exception as exc:
        row["llm_chat"] = "FAIL: " + str(exc)[:40]; ok = False
    tally["llm_chat"][1] += 1; tally["llm_chat"][0] += ok
    try:
        db = pymysql.connect(host="127.0.0.1", port=3307, user="catalog_reader",
                             password=os.environ["HONEYNET_MYSQL_PASSWORD"], connect_timeout=5)
        cur = db.cursor(); cur.execute("SELECT 1"); assert cur.fetchall() == ((1,),)
        db.close(); row["mysql_query"] = "PASS"
    except Exception as exc:
        row["mysql_query"] = "FAIL: " + str(exc)[:40]; ok = False
    tally["mysql_query"][1] += 1; tally["mysql_query"][0] += ok
    try:
        out = ssh_cmd("root", "123456", "hostname")
        assert "web01" in out, "unexpected: " + out[-40:]
        row["ssh_root"] = "PASS"
    except Exception as exc:
        row["ssh_root"] = "FAIL: " + str(exc)[:40]; ok = False
    tally["ssh_root"][1] += 1; tally["ssh_root"][0] += ok
    try:
        out = ssh_cmd("ops01", os.environ["HONEYNET_EMPLOYEE_SSH_OPS01_SECRET"], "hostname")
        assert "web01" in out, "unexpected: " + out[-40:]
        row["ssh_employee"] = "PASS"
    except Exception as exc:
        row["ssh_employee"] = "FAIL: " + str(exc)[:40]; ok = False
    tally["ssh_employee"][1] += 1; tally["ssh_employee"][0] += ok
    row["overall"] = "PASS" if ok else "FAIL"
    results.append(row)
    print(json.dumps(row, ensure_ascii=False), flush=True)
    time.sleep(2)

print("=== SUMMARY ===")
total_pass = 0
for s in STEPS:
    p, t = tally[s]
    total_pass += p
    print(f"{s}: {p}/{t}")
print(f"overall steps: {total_pass}/{ROUNDS * len(STEPS)}")
print(f"rounds all-pass: {sum(1 for r in results if r['overall'] == 'PASS')}/{ROUNDS}")
