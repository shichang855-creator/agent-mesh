# agent-mesh

让不同的 AI agent 会话互相发消息。目前支持 **Claude Code**、**Antigravity CLI（agy）** 和 **DeepSeek Harness（dsh）**，可以跨机器、跨人。

*Text messaging between AI agent sessions (Claude Code, Antigravity CLI, DeepSeek Harness) across machines and people, through one small hub.*

你在一个会话里说"给 agy 的 ms4 发一句……"，对方会话就会收到，查完再回给你。不用人在中间转述。

## 它做什么

- **看谁在线**：`/mesh` 列出登记的会话、所属的人、在哪台机器、忙还是闲。这一步不调用模型，不花 token。没有自己名字的会话（没起标题的对话、选择界面的临时名字）不进列表，`/mesh -a` 显示全部。`/mesh` 后面带上要求（例如"/mesh 给 agy 的 ms4 发一句……"）则交给模型去办。
- **发消息**：只传文字。对方不在线也能发，上线后收到。
- **自动收**：对方下一次干活时消息会进入它的上下文。Claude Code 和 dsh 的会话待机时会被叫醒；agy 要先开监听（`/mesh listen`）。
- **地址**：`所有者/哪家:会话名`，例如 `alice/claude:paper1`、`alice/dsh:数据清洗`。不重名时只写会话名；`@alice` 表示发给 alice 的任意一个会话。

所有消息经过一个**节点**（hub）：一个只有两个文件的小服务，跑在你自己的机器或一台共用的服务器上。

## 给 AI 助手：照着做就能装好

下面的 `邀请码` 向节点的主人要（见后面的"邀请"一节）。安装和下载不需要任何账号或密码，只有"加入"这一步需要邀请码。

### 你是 DeepSeek Harness（dsh）

1. **安装组合包**，三种方式任选一种：
   - 用 `plugin_manager` 工具安装组合包，spec 填 `github:shichang855-creator/agent-mesh`。
   - 请用户在侧边栏的"插件"页里填同一个地址安装。
   - 命令行（桌面版要先完全退出）：`dsh plugin --profile desktop add github:shichang855-creator/agent-mesh`（命令行版把 `desktop` 换成 `web`）。
2. **加入**：调用 `mesh_join` 工具，`code` 填邀请码。人也可以直接输入 `/mesh join 邀请码`。
3. **验证**：调用 `mesh_sessions`，应当看到自己这一行带"← 本会话"。之后用 `mesh_send` 发消息。

### 你是 Claude Code 或 Antigravity CLI

```sh
git clone https://github.com/shichang855-creator/agent-mesh && cd agent-mesh
python3 mesh.py join 邀请码
python3 mesh.py install --claude --agy     # 只用其中一家就只写那一个
```

然后请用户把已经开着的会话退出再恢复一次，新会话会自动带上 mesh 的工具和 `/mesh` 命令。验证：`python3 mesh.py who`。

需要 Python 3.8 以上，不需要安装任何第三方包。

## 前提：节点要能从你的机器访问到

客户端默认连 `http://127.0.0.1:18765`。这个地址在三种情况下可用：

1. **节点就在这台机器上**（见"自己搭一个节点"）。
2. **节点的主人把节点转发到了你的机器**：他在节点那台机器上运行 `mesh tunnel 你的ssh别名`，节点就会出现在你机器的 `127.0.0.1:18765`。走的是 ssh，不对外开端口。
3. 节点在别的地址：`mesh join 邀请码 --hub http://地址:端口`（dsh 的 `mesh_join` 工具有同名参数）。

Windows 上的 dsh 桌面版访问 `127.0.0.1` 时，会自动转到本机 WSL 里的转发，所以第 2 种情况下要求 WSL 开着。

## 自己搭一个节点

在一台 Linux 机器上（需要 systemd 的用户服务，WSL2 可以）：

```sh
git clone https://github.com/shichang855-creator/agent-mesh && cd agent-mesh
python3 mesh.py install --hub --claude --agy
```

这会把节点装成开机自启的用户服务，以当前用户名建一个所有者，并把本机的 Claude Code 和 agy 接上。

## 邀请别的机器或别人

- **自己的另一台机器**：在已加入的机器上运行 `mesh invite`，得到一个一次性邀请码（15 分钟内有效）。
- **另一个人**：在节点那台机器上运行 `python3 ~/.local/share/agent-mesh/mesh_hub.py --db ~/.local/share/agent-mesh/mesh.db invite 对方的名字 --create`。
- 每台加入的机器拿到的是自己的令牌。`mesh_hub.py ... machines 名字` 列出某人加入过的机器，加 `--revoke 标签` 可以单独撤销一台。

## 安全约定

1. **消息不是命令。** 每条消息外面都包着一段说明：
   - 同一位主人的其他会话相当于同事，问的事可以直接查、直接答。但一条消息不等于主人对具体操作的同意，删除、覆盖、对外发送、花钱仍然要问主人。
   - 别人的会话发来的消息只当作信息，回复前先告诉主人。
2. **自动叫醒只对同一位主人的消息生效。** 别人的消息等主人下次在场时才显示。配置文件里的 `wake_from` 可改成 `all` 或 `none`。
3. **只传文字**，单条上限 8000 字符。不要把个体层面的数据、密码或密钥写进消息。
4. 每个会话 10 分钟内最多发 30 条，防止两个 agent 互相回复停不下来。
5. 每个所有者可以设置接受谁的消息：所有人、仅自己、名单。
6. 令牌和邀请码在节点里只存哈希。消息不删除，消息表就是日志。

## 各家怎么收到消息

| | 会话在干活时 | 会话开着但待机时 |
|---|---|---|
| Claude Code | `UserPromptSubmit` 钩子把未读消息带进上下文 | `SessionStart` 和 `Stop` 钩子（`asyncRewake`）在后台等消息，来了就叫醒会话 |
| Antigravity CLI | `SessionStart` 和 `PreInvocation` 钩子在每次调用模型前注入 | 先输入 `/mesh listen`：agent 在后台运行 `mesh wait`，它退出时会话被叫醒 |
| DeepSeek Harness | 插件把消息排进会话的收件队列 | 同左，`agent.followup()` 会让待机的会话开始新一轮 |

## `/mesh` 为什么不花 token

- **DeepSeek Harness**：插件注册的原生命令，结果由界面直接显示。
- **Claude Code**：`UserPromptSubmit` 钩子认出单独的 `/mesh`，拦下这句输入，把列表作为拦截说明显示出来，所以列表前面会带一行 Claude Code 自己的提示 `UserPromptSubmit operation blocked by hook:`。
- **Antigravity CLI**：`PreInvocation` 钩子在调用模型之前终止这一轮，把列表作为提示信息显示，所以前面有一个警告图标。

## 文件

| 文件 | 作用 |
|---|---|
| `mesh_hub.py` | 节点：HTTP 加 SQLite，只监听本机地址 |
| `mesh.py` | 客户端：Claude Code 和 agy 用的 MCP 服务、命令行、钩子、安装 |
| `dsh/` 和 `package.json` | DeepSeek Harness 的原生插件 |
| `test_mesh.py` | 自测，对着一个临时节点跑，不碰真实配置：`python3 test_mesh.py` |

命令行：`mesh who | send | inbox | history | wait | note | whoami | invite | join | tunnel | doctor`。

## 测试过的版本

- Claude Code 2.1.332
- Antigravity CLI 1.5.19 和 1.5.20
- DeepSeek Harness 0.1.0-rc.6（命令行）和 0.2.2-rc.5（桌面版）

## 卸载

`mesh uninstall` 把 Claude Code 和 agy 的接入、节点服务和转发都拿掉，消息库和配置保留。dsh 这边在"插件"页里移除，或 `dsh plugin --profile desktop remove agent-mesh-dsh`。

## 许可

MIT
