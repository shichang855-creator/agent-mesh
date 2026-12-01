#!/usr/bin/env python3
"""End-to-end check of the hub and the client against a throwaway hub on a spare port.

    python3 test_mesh.py

Nothing here touches the real hub, config or any agent's settings.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = 18799
tmp = Path(tempfile.mkdtemp(prefix="meshtest-"))
db = tmp / "mesh.db"
passed = failed = 0


def check(what, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
    else:
        failed += 1
    print("%s %s%s" % ("ok  " if ok else "FAIL", what, "" if ok else "  <- " + str(detail)[:300]))


def hub(*args):
    return subprocess.run([sys.executable, str(HERE / "mesh_hub.py"), "--db", str(db)] + list(args),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)


def cfg_for(owner, token):
    path = tmp / ("%s.json" % owner)
    path.write_text(json.dumps({"hub": "http://127.0.0.1:%d" % PORT, "owner": owner, "token": token}))
    return str(path)


def mesh(who, *args, stdin=None, owner="alice"):
    """Run the client as a given session: who is client:name or client:name:ext."""
    parts = who.split(":")
    env = dict(os.environ, MESH_CONFIG=CFG[owner], MESH_STATE=str(tmp / "state"),
               MESH_CLIENT=parts[0], MESH_NAME=parts[1], MESH_EXT_ID=parts[2] if len(parts) > 2 else "")
    out = subprocess.run([sys.executable, str(HERE / "mesh.py")] + list(args), input=stdin, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    return out.returncode, out.stdout.strip(), out.stderr.strip()


server = subprocess.Popen([sys.executable, str(HERE / "mesh_hub.py"), "--db", str(db), "serve", "--port", str(PORT)],
                          stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                "http://127.0.0.1:%d/health" % PORT, timeout=1).read()
            break
        except Exception:
            time.sleep(0.1)
    CFG = {"alice": cfg_for("alice", hub("owner", "add", "alice").stdout.strip()),
           "bob": cfg_for("bob", hub("owner", "add", "bob").stdout.strip())}
    stored = b"".join(f.read_bytes() for f in tmp.glob("mesh.db*"))     # main file and write-ahead log
    check("token is not stored in clear", b"alice" in stored and
          json.load(open(CFG["alice"]))["token"].encode() not in stored)

    code, out, err = mesh("claude:cowork:c1", "whoami")
    check("register a Claude session", code == 0 and "alice/claude:cowork" in out, out + err)
    code, out, err = mesh("agy:ms4:a1", "whoami")
    check("register an agy session", "alice/agy:ms4" in out, out + err)
    mesh("claude:ms4:c2", "whoami")

    code, out, err = mesh("claude:cowork:c1", "send", "ms4", "hello")
    check("a bare name shared by two sessions is refused with both addresses",
          code == 1 and "alice/claude:ms4" in err and "alice/agy:ms4" in err, err)
    code, out, err = mesh("claude:cowork:c1", "send", "agy:ms4", "第一条：你好 agy")
    check("send to agy:ms4", code == 0 and "alice/agy:ms4" in out, out + err)
    code, out, err = mesh("claude:ms4:c2", "inbox")
    check("the Claude session with the same name does not get it", "没有新消息" in out, out)
    code, out, err = mesh("agy:ms4:a1", "inbox", "--peek")
    check("agy:ms4 sees it (peek)", "你好 agy" in out and "同一位主人" in out and "直接查、直接答" in out, out)
    code, out, err = mesh("agy:ms4:a1", "inbox")
    code2, out2, _ = mesh("agy:ms4:a1", "inbox")
    check("read once, then gone", "你好 agy" in out and "没有新消息" in out2, out2)
    code, out, err = mesh("agy:ms4:a1", "send", "cowork", "收到，这是回复", "--reply", "1")
    code, out, err = mesh("claude:cowork:c1", "hook", "claude-prompt", stdin="{}")
    check("Claude prompt hook prints the reply as plain text", "这是回复" in out and "回复 #1" in out, out + err)
    code, out, err = mesh("claude:cowork:c1", "history", "--with", "agy:ms4")
    check("history shows both directions", "你好 agy" in out and "这是回复" in out, out)

    mesh("claude:cowork:c1", "send", "agy:ms4", "第二条：给钩子的")
    code, out, err = mesh("agy:ms4:a1", "hook", "agy-pre", stdin=json.dumps({"conversationId": "a1"}))
    step = json.loads(out)["injectSteps"][0]["systemMessage"]
    check("agy hook returns a plain injected system message",
          "给钩子的" in step["systemMessage"] and list(step) == ["systemMessage"], out)
    code, out, err = mesh("agy:ms4:a1", "hook", "agy-pre", stdin=json.dumps({"conversationId": "a1"}))
    check("agy hook with nothing new returns {}", out == "{}", out)

    mesh("claude:cowork:c1", "send", "@alice", "发给主人的任意会话")
    code, out, err = mesh("claude:cowork:c1", "inbox")
    check("the sender does not receive its own @owner message", "没有新消息" in out, out)
    code, out, err = mesh("agy:ms4:a1", "inbox")
    check("another session of the owner does", "任意会话" in out, out)

    mesh("claude:cowork:c1", "send", "agy:ms4", "改名前发的")
    code, out, err = mesh("agy:blood-sugar:a1", "inbox")
    check("unread mail follows a renamed session (same native id)", "改名前发的" in out, out + err)
    code, out, err = mesh("claude:cowork:c1", "who")
    check("the old name is gone from the list", "agy:blood-sugar" in out and "agy:ms4" not in out, out)

    code, out, err = mesh("cli:bob-laptop", "send", "alice/claude:cowork", "别人发来的", owner="bob")
    check("another owner can write by default", code == 0, out + err)
    code, out, err = mesh("claude:cowork:c1", "inbox")
    check("and it carries the rule for other owners", "别人的会话" in out and "bob/cli:bob-laptop" in out and "先告诉主人" in out, out)
    hub("owner", "accept", "alice", "owner")
    code, out, err = mesh("cli:bob-laptop", "send", "alice/claude:cowork", "再发一次", owner="bob")
    check("accept=owner refuses other owners", code == 1 and "does not accept" in err, out + err)
    hub("owner", "accept", "alice", "all")

    started = time.time()
    waiter = subprocess.Popen(
        [sys.executable, str(HERE / "mesh.py"), "wait", "--timeout", "30"], stdout=subprocess.PIPE,
        universal_newlines=True,
        env=dict(os.environ, MESH_CONFIG=CFG["alice"], MESH_STATE=str(tmp / "state"), MESH_CLIENT="agy",
                 MESH_NAME="blood-sugar", MESH_EXT_ID="a1"))
    time.sleep(1.5)
    mesh("claude:cowork:c1", "send", "blood-sugar", "把等待的人叫醒")
    out = waiter.communicate(timeout=20)[0]
    check("wait returns as soon as a message arrives (%.1fs)" % (time.time() - started - 1.5),
          "叫醒" in out and time.time() - started < 6, out)

    started = time.time()
    code, out, err = mesh("cli:bob-laptop", "wait", "--timeout", "3", owner="bob")
    check("wait gives up at its timeout", "没有新消息" in out and time.time() - started < 40, out)

    for i in range(31):
        code, out, err = mesh("claude:spammer:c9", "send", "blood-sugar", "n%d" % i)
    check("the 31st message in ten minutes is refused", code == 1 and "stop and wait" in err, err)

    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mesh_send", "arguments": {"to": "agy:blood-sugar", "text": "来自 MCP 工具"}}},
             {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "mesh_sessions", "arguments": {}}},
             {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "mesh_send", "arguments": {"to": "nobody", "text": "x"}}},
             {"jsonrpc": "2.0", "id": 6, "method": "resources/list"}]
    code, out, err = mesh("claude:cowork:c1", "mcp", stdin="\n".join(json.dumps(x) for x in lines) + "\n")
    got = {r["id"]: r for r in (json.loads(x) for x in out.splitlines())}
    check("MCP initialize", got[1]["result"]["serverInfo"]["name"] == "agent-mesh" and "instructions" in got[1]["result"], out)
    check("MCP lists six tools", len(got[2]["result"]["tools"]) == 6, got[2])
    check("MCP send works", "已发给 alice/agy:blood-sugar" in got[3]["result"]["content"][0]["text"], got[3])
    check("MCP sessions marks this session", "本会话" in got[4]["result"]["content"][0]["text"], got[4])
    check("MCP reports a bad address as a tool error", got[5]["result"]["isError"] is True, got[5])
    check("MCP rejects unknown methods", got[6]["error"]["code"] == -32601, got[6])
    code, out, err = mesh("claude:cowork:c1", "who")
    check("the session goes offline when the MCP server ends", "○ alice/claude:cowork" in out, out)

    code, out, err = mesh("cli:bob-laptop", "show", "--default", owner="bob")
    check("mesh show --default opens all of an owner's sessions to others", code == 0 and "默认：公开" in out, out + err)
    code, out, err = mesh("cli:bob-laptop", "who", owner="bob")
    code2, out2, _ = mesh("cli:bob-laptop", "who", "-a", owner="bob")
    hub("forget", "alice/claude:spammer")
    check("a session without a name of its own is listed only while online",
          "bob/cli:bob-laptop" in out and "bob/cli:bob-laptop" in out2, out)
    import sqlite3
    side = sqlite3.connect(str(db))
    side.execute("UPDATE sessions SET last_seen=last_seen-600 WHERE client='cli'")
    side.commit()
    side.close()
    code, out, err = mesh("claude:cowork:c1", "who")
    code2, out2, _ = mesh("claude:cowork:c1", "who", "-a")
    check("and drops out of the list once offline, but not out of -a",
          "bob-laptop" not in out and "bob-laptop" in out2 and "spammer" not in out2, out)

    code, out, err = mesh("claude:cowork:c1", "invite")
    invite = out.split("邀请码：")[1].split()[0]
    newcfg = tmp / "newmachine.json"
    env = dict(os.environ, MESH_CONFIG=str(newcfg), MESH_STATE=str(tmp / "state"), MESH_CLIENT="cli", MESH_NAME="new-box", MESH_EXT_ID="")
    def fresh(*args):
        out = subprocess.run([sys.executable, str(HERE / "mesh.py")] + list(args), env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        return out.returncode, out.stdout.strip(), out.stderr.strip()
    code, out, err = fresh("join", invite.lower().replace("-", " "), "--hub", "http://127.0.0.1:%d" % PORT)
    made = json.load(open(str(newcfg))) if newcfg.exists() else {}
    check("an invite code lets a new machine join and get its own token",
          code == 0 and made.get("owner") == "alice" and made.get("token") not in (None, json.load(open(CFG["alice"]))["token"]), out + err)
    code, out, err = fresh("whoami")
    check("the joined machine acts as the same owner", "alice/cli:new-box" in out, out + err)
    code, out, err = fresh("join", invite, "--hub", "http://127.0.0.1:%d" % PORT, "--force")
    check("the same code cannot be used twice", code == 1 and "already used" in err, out + err)
    code, out, err = fresh("join", "AAAA-BBBB-CCCC", "--hub", "http://127.0.0.1:%d" % PORT, "--force")
    check("an unknown code is refused", code == 1 and "not known" in err, out + err)
    made2 = hub("invite", "carol", "--create").stdout.split()[0]
    carolcfg = tmp / "carol.json"
    env = dict(env, MESH_CONFIG=str(carolcfg))
    code, out, err = fresh("join", made2, "--hub", "http://127.0.0.1:%d" % PORT)
    check("the hub owner can invite a new person", code == 0 and json.load(open(str(carolcfg)))["owner"] == "carol", out + err)
    check("the hub lists machines that joined", "joined" in hub("machines", "carol").stdout, hub("machines", "carol").stdout)
    label = hub("machines", "carol").stdout.split("  ")[0].strip()
    hub("machines", "carol", "--revoke", label)
    env = dict(env, MESH_CONFIG=str(carolcfg))
    code, out, err = fresh("whoami")
    check("a revoked machine is cut off", code == 1 and "unknown token" in err, out + err)
    hub("owner", "rotate", "alice")
    env = dict(env, MESH_CONFIG=str(newcfg))
    code, out, err = fresh("whoami")
    check("rotating an owner's token also cuts off machines that joined by invite", code == 1 and "unknown token" in err, out + err)

    env = dict(os.environ, MESH_CONFIG=CFG["bob"], MESH_STATE=str(tmp / "state"), MESH_CLIENT="cli", MESH_NAME="untitled-1a2b3c4d", MESH_EXT_ID="")
    def nameless(*args):
        out = subprocess.run([sys.executable, str(HERE / "mesh.py")] + list(args), env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        return out.returncode, out.stdout.strip(), out.stderr.strip()
    nameless("whoami")
    code, own, err = nameless("who")
    code, out, err = mesh("cli:bob-laptop", "who", owner="bob")
    code2, out2, _ = mesh("cli:bob-laptop", "who", "-a", owner="bob")
    check("a session with no name is not listed for others even while online, only with -a",
          "untitled-1a2b3c4d" not in out and "untitled-1a2b3c4d" in out2, out)
    check("but it always sees its own row", "untitled-1a2b3c4d" in own and "本会话" in own, own)

    code, out, err = mesh("claude:ms4:c2", "hook", "claude-prompt", stdin=json.dumps({"prompt": "/mesh"}), owner="bob")
    block = json.loads(out)
    check("Claude prompt hook answers a bare /mesh itself and blocks the prompt",
          block["decision"] == "block" and "bob/claude:ms4" in block["reason"] and "本会话" in block["reason"]
          and block["hookSpecificOutput"]["suppressOriginalPrompt"] is True, out)
    code, out, err = mesh("claude:ms4:c2", "hook", "claude-prompt", stdin=json.dumps({"prompt": "/mesh 给 cowork 发一句"}), owner="bob")
    check("/mesh with a request is left to the model", "decision" not in out, out)
    code, out, err = mesh("agy:blood-sugar:a1", "hook", "agy-pre",
                          stdin=json.dumps({"conversationId": "a1", "hookEventName": "PreInvocation", "lastUserInput": "/mesh"}), owner="bob")
    stop = json.loads(out)
    check("agy hook answers a bare /mesh and stops before the model",
          stop["terminationBehavior"] == "terminate" and "bob/agy:blood-sugar" in stop["injectSteps"][0]["errorMessage"]["userMessage"], out)

    import hashlib
    def leave_note(who, unread, age=0):
        (tmp / "state").mkdir(exist_ok=True)
        key = hashlib.sha1(who.encode()).hexdigest()[:16]
        (tmp / "state" / ("unread-%s.json" % key)).write_text(json.dumps({"unread": unread, "ts": time.time() - age}))
    mesh("claude:noted:n1", "whoami", owner="bob")
    mesh("claude:ms4:c2", "send", "claude:noted", "有便条时的测试", owner="bob")
    leave_note("claude:noted", 0)
    code, out, err = mesh("claude:noted:n1", "hook", "claude-prompt", stdin=json.dumps({"prompt": "hi"}), owner="bob")
    check("a fresh 'nothing new' note from the MCP server spares the hook its round trip", out == "", out)
    leave_note("claude:noted", 0, age=300)
    code, out, err = mesh("claude:noted:n1", "hook", "claude-prompt", stdin=json.dumps({"prompt": "hi"}), owner="bob")
    check("a stale note is not trusted: the hook asks the hub", "有便条时的测试" in out, out)
    mesh("claude:ms4:c2", "send", "claude:noted", "第二条", owner="bob")
    leave_note("claude:noted", 1)
    code, out, err = mesh("claude:noted:n1", "hook", "claude-prompt", stdin=json.dumps({"prompt": "hi"}), owner="bob")
    check("a note that says mail is waiting makes the hook fetch it", "第二条" in out, out)

    code, out, err = mesh("cli:bob-laptop", "invite", "--for", "dave", owner="bob")
    check("someone who is not the hub's admin cannot invite another person", code == 1 and "admin" in err, out + err)
    admin_cfg = tmp / "admin.json"
    admin_cfg.write_text(json.dumps({"hub": "http://127.0.0.1:%d" % PORT, "owner": "alice", "token": hub("owner", "rotate", "alice").stdout.strip()}))
    env = dict(os.environ, MESH_CONFIG=str(admin_cfg), MESH_STATE=str(tmp / "state"), MESH_CLIENT="cli", MESH_NAME="admin-box", MESH_EXT_ID="")
    made = subprocess.run([sys.executable, str(HERE / "mesh.py"), "invite", "--for", "dave"], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    davecfg = tmp / "dave.json"
    env = dict(env, MESH_CONFIG=str(davecfg))
    joined = subprocess.run([sys.executable, str(HERE / "mesh.py"), "join", made.stdout.split("邀请码：")[1].split()[0], "--hub", "http://127.0.0.1:%d" % PORT],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    check("the hub's admin (its first owner) can invite another person from any machine",
          joined.returncode == 0 and json.load(open(str(davecfg)))["owner"] == "dave", made.stdout + made.stderr + joined.stderr)

    import urllib.request
    def api(path, payload, who="bob"):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + json.load(open(CFG[who]))["token"]})
        return json.load(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5))
    mesh("claude:acker:k1", "whoami", owner="bob")
    mesh("claude:ms4:c2", "send", "claude:acker", "先看后确认", owner="bob")
    seen = api("/v1/inbox", {"client": "claude", "as": "acker", "peek": True})["messages"]
    again = api("/v1/inbox", {"client": "claude", "as": "acker", "peek": True})["messages"]
    check("looking at mail with peek leaves it unread", len(seen) == 1 and len(again) == 1, seen)
    done = api("/v1/ack", {"client": "claude", "as": "acker", "ids": [seen[0]["id"]]})
    left = api("/v1/inbox", {"client": "claude", "as": "acker"})["messages"]
    check("acknowledging it marks it read", done["acked"] == 1 and left == [], done)
    other = api("/v1/ack", {"client": "claude", "as": "ms4", "ids": [seen[0]["id"]]})
    check("a session cannot acknowledge mail that is not its own", other["acked"] == 0, other)

    first = api("/v1/send", {"client": "claude", "as": "ms4", "to": "claude:acker", "body": "只该存一次", "key": "k-123"})
    again = api("/v1/send", {"client": "claude", "as": "ms4", "to": "claude:acker", "body": "只该存一次", "key": "k-123"})
    other = api("/v1/send", {"client": "claude", "as": "ms4", "to": "claude:acker", "body": "另一条", "key": "k-456"})
    got = api("/v1/inbox", {"client": "claude", "as": "acker"})["messages"]
    check("a send repeated with the same key is stored once and answered with the first result",
          first["id"] == again["id"] and again.get("duplicate") is True and other["id"] != first["id"]
          and [m["body"] for m in got] == ["只该存一次", "另一条"], (first, again, got))

    hint = lambda prompt: json.dumps({"session_id": "wb-conv-1", "cwd": "/tmp", "prompt": prompt})
    mesh("workbuddy:报销整理:wb-conv-1", "hook", "wb-start", stdin=hint(""), owner="bob")
    code, out, err = mesh("workbuddy:报销整理:wb-conv-1", "hook", "wb-prompt", stdin=hint("/mesh"), owner="bob")
    answer = json.loads(out)
    check("WorkBuddy prompt hook answers a bare /mesh itself and stops the prompt",
          answer["continue"] is False and "bob/workbuddy:报销整理" in answer["reason"] and "本会话" in answer["reason"], out)
    mesh("claude:ms4:c2", "send", "workbuddy:报销整理", "给 WorkBuddy 的第一条", owner="bob")
    code, out, err = mesh("workbuddy:报销整理:wb-conv-1", "hook", "wb-prompt", stdin=hint("继续"), owner="bob")
    check("WorkBuddy prompt hook adds waiting mail to the context", code == 0 and "给 WorkBuddy 的第一条" in out, out + err)
    code, out, err = mesh("workbuddy:报销整理:wb-conv-1", "hook", "wb-stop", stdin=hint(""), owner="bob")
    check("WorkBuddy stop hook lets the turn end when nothing arrived", code == 0 and out == "", out + err)
    mesh("claude:ms4:c2", "send", "workbuddy:报销整理", "回合中途到的", owner="bob")
    code, out, err = mesh("workbuddy:报销整理:wb-conv-1", "hook", "wb-stop", stdin=hint(""), owner="bob")
    check("WorkBuddy stop hook hands over mail that arrived during the turn (exit code 2)",
          code == 2 and "回合中途到的" in out, "%s %s %s" % (code, out, err))

    # ---- a person's own login, used by the /app page ----
    import base64, hashlib, re, struct, urllib.error
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(path, payload, token=None):
        """POST with a given token (or none); returns (status, reply)."""
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), data=json.dumps(payload).encode(), headers=headers)
        try:
            with direct.open(req, timeout=30) as res:
                return res.status, json.load(res)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err)

    bob_token = json.load(open(CFG["bob"]))["token"]
    status, got = call("/v1/invite", {"person": True}, bob_token)
    check("a session's token cannot make a code for the person's own login", status == 403, got)
    status, got = call("/v1/register", {"client": "me", "as": "手机"}, bob_token)
    check("a session's token cannot register as the person", status == 403, got)
    made = hub("invite", "bob", "--person").stdout
    pcode = made.split()[0]
    check("the hub's own command makes a person code", "person's own login" in made, made)
    status, got = call("/v1/join", {"code": pcode, "label": "x"})
    check("a person code is refused at the machine door and stays usable", status == 403 and "/app" in got["error"], got)
    mcode = hub("invite", "bob").stdout.split()[0]
    status, got = call("/v1/join", {"code": mcode, "label": "x", "person": True})
    check("a machine code is refused at the person door", status == 403 and "--person" in got["error"], got)
    status, got = call("/v1/join", {"code": pcode, "label": "手机", "person": True})
    check("the person logs in with the code", status == 200 and got.get("person") is True and got.get("owner") == "bob", got)
    ptoken = got["token"]
    status, got = call("/v1/register", {"client": "claude", "as": "手机", "host": "iPhone"}, ptoken)
    check("a person's login always speaks as owner/me:device, whatever client it names", got.get("label") == "bob/me:手机", got)
    status, got = call("/v1/send", {"as": "手机", "to": "claude:acker", "body": "本人发的：查一下磁盘"}, ptoken)
    check("the person sends to a session", status == 200 and got.get("to") == "bob/claude:acker", got)
    asked = got["id"]
    code, out, err = mesh("claude:acker:k1", "inbox", owner="bob")
    check("the session is told the owner wrote it in person",
          "主人本人发来的消息" in out and "bob/me:手机" in out and "查一下磁盘" in out and "同一位主人的其他会话" not in out, out + err)
    mesh("claude:acker:k1", "send", "me:手机", "磁盘还剩 40%", "--reply", str(asked), owner="bob")
    status, got = call("/v1/wait", {"as": "手机", "timeout": 1, "after": 0}, ptoken)
    check("the person's device is woken by the reply", status == 200 and got.get("new") == 1, got)
    status, box = call("/v1/inbox", {"as": "手机", "peek": True}, ptoken)
    newest = box["messages"][-1]["id"]
    began = time.time()
    status, got = call("/v1/wait", {"as": "手机", "timeout": 1, "after": newest}, ptoken)
    check("mail it has already looked at does not wake it again",
          got.get("new") == 0 and got.get("unread") == 1 and time.time() - began > 0.8, got)
    code, out, err = mesh("claude:acker:k1", "who", owner="bob")
    check("the list marks the person's device", any("bob/me:手机" in line and "本人" in line for line in out.splitlines()), out)
    status, got = call("/v1/invite", {"person": True}, ptoken)
    check("a logged-in person can make a code for another of their devices", status == 200 and got.get("person") is True, got)
    out = hub("machines", "bob").stdout
    check("the hub lists the device as the person's own login", any("手机" in line and "person's own login" in line for line in out.splitlines()), out)
    status, got = call("/v1/logout", {"as": "手机"}, ptoken)
    status2, got2 = call("/v1/whoami", {}, ptoken)
    check("logging out withdraws the device's token", got.get("withdrawn") == 1 and status2 == 401, (got, got2))

    def fetch(path):
        with direct.open("http://127.0.0.1:%d%s" % (PORT, path), timeout=20) as res:
            return res.status, res.headers, res.read()
    status, headers, body = fetch("/app")
    policy = headers.get("Content-Security-Policy", "")
    script = re.search(rb"<script>(.*?)</script>", body, re.S).group(1)
    sheet = re.search(rb"<style>(.*?)</style>", body, re.S).group(1)
    digest = lambda data: "'sha256-%s'" % base64.b64encode(hashlib.sha256(data).digest()).decode()
    check("the page comes with a policy that lets only its own script and style sheet run",
          status == 200 and "script-src %s;" % digest(script) in policy and "style-src %s;" % digest(sheet) in policy
          and "connect-src 'self'" in policy and "unsafe" not in policy, policy)
    status, headers, body = fetch("/app/icon-192.png")
    check("the icon is a PNG of the size asked for",
          body[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", body[16:24]) == (192, 192), body[:24])
    status, headers, body = fetch("/app/manifest.webmanifest")
    check("the manifest presents the page as an app", json.loads(body.decode())["display"] == "standalone", body)

    door = subprocess.Popen([sys.executable, str(HERE / "mesh.py"), "phone", "--listen", "127.0.0.1", "--port", str(PORT + 1)],
                            env=dict(os.environ, MESH_CONFIG=CFG["bob"], MESH_STATE=str(tmp / "state")),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    try:
        first = door.stdout.readline()
        check("mesh phone says where the phone should go", "http://127.0.0.1:%d/app/" % (PORT + 1) in first, first)
        with direct.open("http://127.0.0.1:%d/app/" % (PORT + 1), timeout=10) as res:
            through = res.read()
        req = urllib.request.Request("http://127.0.0.1:%d/v1/whoami" % (PORT + 1), data=b"{}",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + bob_token})
        with direct.open(req, timeout=10) as res:
            seen = json.load(res)
        check("the page and the hub's answers come through that door", b"<title>mesh</title>" in through and seen.get("owner") == "bob", seen)
    finally:
        door.terminate()
    code = subprocess.run([sys.executable, str(HERE / "mesh.py"), "phone", "--listen", "0.0.0.0"],
                          env=dict(os.environ, MESH_CONFIG=CFG["bob"], MESH_STATE=str(tmp / "state")),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    check("mesh phone refuses to listen on every network", code.returncode == 1 and "0.0.0.0" in code.stderr, code.stderr)

    # ---- close collaborators: another owner whose messages may wake and be answered ----
    ecode = hub("invite", "erin", "--create").stdout.split()[0]
    status, got = call("/v1/join", {"code": ecode, "label": "erin-pc"})
    erin = got["token"]
    call("/v1/register", {"client": "claude", "as": "paper"}, erin)
    mesh("claude:acker:k1", "inbox", owner="bob")                       # start from an empty box
    call("/v1/send", {"client": "claude", "as": "paper", "to": "bob/claude:acker", "body": "外人发的第一条"}, erin)
    status, got = call("/v1/wait", {"client": "claude", "as": "acker", "own_only": True, "timeout": 0.2}, bob_token)
    check("a message from someone who is not a collaborator does not count for waking",
          got.get("unread") == 1 and got.get("unread_own") == 0, got)
    code, out, err = mesh("claude:acker:k1", "inbox", owner="bob")
    check("and is shown as information only", "外人发的第一条" in out and "先告诉主人" in out and "密切合作者" not in out, out)
    code, out, err = mesh("claude:acker:k1", "trust", "nobody-by-that-name", owner="bob")
    check("naming an unknown person as collaborator is refused", code == 1 and "no owner" in err, out + err)
    code, out, err = mesh("claude:acker:k1", "trust", "bob", owner="bob")
    check("naming yourself is refused", code == 1, out + err)
    code, out, err = mesh("claude:acker:k1", "trust", "erin", owner="bob")
    check("mesh trust names a collaborator", code == 0 and "erin" in out, out + err)
    call("/v1/send", {"client": "claude", "as": "paper", "to": "bob/claude:acker", "body": "合作者发的"}, erin)
    status, got = call("/v1/wait", {"client": "claude", "as": "acker", "own_only": True, "timeout": 0.2}, bob_token)
    check("a collaborator's message counts for waking", got.get("unread_own") == 1, got)
    call("/v1/visibility", {"default": True}, erin)
    code, out, err = mesh("claude:acker:k1", "who", owner="bob")
    check("the list marks a collaborator's sessions", any("erin/claude:paper" in line and "合作者" in line for line in out.splitlines()), out)
    code, out, err = mesh("claude:acker:k1", "hook", "claude-prompt", stdin="{}", owner="bob")
    check("and is shown under the collaborator rule: answer, but do not act or hand anything over",
          "合作者发的" in out and "密切合作者" in out and "直接答" in out and "不要把主人的文件" in out and "先告诉主人" not in out, out + err)
    status, got = call("/v1/wait", {"client": "claude", "as": "paper", "own_only": True, "timeout": 0.2}, erin)
    mesh("claude:acker:k1", "send", "erin/claude:paper", "回给合作者", owner="bob")
    status, got = call("/v1/wait", {"client": "claude", "as": "paper", "own_only": True, "timeout": 0.2}, erin)
    check("trust goes one way: the other side is not woken unless it trusts back", got.get("unread") == 1 and got.get("unread_own") == 0, got)
    code, out, err = mesh("claude:acker:k1", "trust", "erin", "--remove", owner="bob")
    call("/v1/send", {"client": "claude", "as": "paper", "to": "bob/claude:acker", "body": "取消之后发的"}, erin)
    status, got = call("/v1/wait", {"client": "claude", "as": "acker", "own_only": True, "timeout": 0.2}, bob_token)
    check("removing the collaborator puts their messages back behind the owner", code == 0 and got.get("unread_own") == 0 and got.get("unread") == 1, (out, got))
    mesh("claude:acker:k1", "inbox", owner="bob")

    # ---- who sees a session: nobody but its owner, until the owner shows it ----
    call("/v1/visibility", {"default": False}, erin)
    call("/v1/register", {"client": "claude", "as": "paper", "cwd": "/home/erin/secret-project", "model": "some-model"}, erin)
    def bob_sees():
        return {item["label"]: item for item in call("/v1/sessions", {"client": "claude", "as": "acker"}, bob_token)[1]["sessions"]}
    check("another person's session is not in the list by default", "erin/claude:paper" not in bob_sees(), list(bob_sees()))
    code, out, err = mesh("claude:acker:k1", "send", "paper", "找不到你", owner="bob")
    check("nor found by its bare name, and the refusal does not name it", code == 1 and "no session matches" in err and "erin" not in err, out + err)
    code, out, err = mesh("claude:acker:k1", "send", "erin/claude:paper", "知道完整地址就能回", owner="bob")
    check("its full address still reaches it, so a reply to a hidden sender works", code == 0 and "erin/claude:paper" in out, out + err)
    status, got = call("/v1/visibility", {"client": "claude", "session": "paper", "show": True}, erin)
    check("the owner shows one session", status == 200 and got["default"] is False and {"label": "erin/claude:paper", "public": True} in got["sessions"], got)
    seen = bob_sees().get("erin/claude:paper") or {}
    check("then others see it, without where it runs or on what", seen.get("public") is True and seen.get("cwd") is None and seen.get("model") is None and seen.get("ext_id") is None, seen)
    status, got = call("/v1/visibility", {"client": "claude", "session": "paper", "show": False}, erin)
    check("and hides it again", "erin/claude:paper" not in bob_sees(), got)
    call("/v1/visibility", {"default": True}, erin)
    check("a session with its own setting keeps it when the default changes", "erin/claude:paper" not in bob_sees(), list(bob_sees()))
    call("/v1/visibility", {"client": "claude", "session": "paper", "show": None}, erin)
    check("and follows the default once that setting is dropped", "erin/claude:paper" in bob_sees(), list(bob_sees()))
    status, got = call("/v1/visibility", {"client": "claude", "session": "no-such", "show": True}, erin)
    check("showing a session that does not exist is refused", status == 404, got)
    def erin_sees():
        return [item["label"] for item in call("/v1/sessions", {"client": "claude", "as": "paper"}, erin)[1]["sessions"]]
    code, out, err = mesh("claude:acker:k1", "hide", owner="bob")
    check("mesh hide takes the session it runs in off other people's lists",
          code == 0 and "隐藏" in out and "bob/claude:acker" not in erin_sees() and "bob/claude:ms4" in erin_sees(), out + err)
    code, out, err = mesh("claude:acker:k1", "who", owner="bob")
    mine = {line.split()[1]: line for line in out.splitlines() if line[:1] in "●○"}
    check("the owner's own list still has it, and marks the ones others can see",
          "公开" not in mine.get("bob/claude:acker", "公开") and "公开" in mine.get("bob/claude:ms4", ""), out)
    code, out, err = mesh("claude:ms4:c2", "show", "claude:acker", owner="bob")
    check("mesh show NAME puts a named session back", code == 0 and "bob/claude:acker" in erin_sees(), out + err)
    code, out, err = mesh("cli:bob-laptop", "hide", owner="bob")
    check("outside a session mesh hide asks which one", code == 1 and "哪个会话" in err, out + err)

    # without /proc (macOS): the same process facts must come out of `ps`
    probe = ("import json, os, mesh; print(json.dumps([[p for p, _ in mesh.parents()], "
             "mesh.parents()[0][1], mesh.started(os.getppid()) == mesh.started(os.getppid()), mesh.started(1 << 30)]))")
    seen = {}
    for label_, extra in (("proc", {}), ("ps", {"MESH_NO_PROC": "1"})):
        got = subprocess.run([sys.executable, "-c", probe], cwd=str(HERE), env=dict(os.environ, **extra),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        seen[label_] = json.loads(got.stdout) if got.returncode == 0 else got.stderr
    check("process ancestry read through ps matches /proc (the path macOS takes)",
          isinstance(seen["ps"], list) and seen["ps"][0] == seen["proc"][0] and seen["ps"][1] == seen["proc"][1]
          and seen["ps"][2] is True and seen["ps"][3] is None and len(seen["ps"][0]) >= 1, seen)

    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    conn.putrequest("POST", "/v1/whoami")
    conn.putheader("Content-Length", "abc")
    conn.endheaders()
    check("a bad Content-Length gets 400", conn.getresponse().status == 400)
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    conn.request("POST", "/v1/whoami", body="{}", headers={"Authorization": "Bearer wrong"})
    check("a wrong token gets 401", conn.getresponse().status == 401)
    check("audit log lists messages", "UNREAD" in hub("log").stdout or "read by" in hub("log").stdout)
finally:
    server.terminate()
print("\n%d passed, %d failed" % (passed, failed))
sys.exit(1 if failed else 0)
