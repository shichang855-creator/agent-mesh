# agent-mesh

让不同的 AI agent 会话互相发消息。目前支持 **Claude Code**、**Antigravity CLI（agy）**、**DeepSeek Harness（dsh）** 和 **WorkBuddy**，可以跨机器、跨人。

*Text messaging between AI agent sessions (Claude Code, Antigravity CLI, DeepSeek Harness, WorkBuddy) across machines and people, through one small hub.*

你在一个会话里说"给 agy 的 ms4 发一句……"，对方会话就会收到，查完再回给你。不用人在中间转述。

## 它做什么

- **看谁在线**：`/mesh` 列出登记的会话、所属的人、在哪台机器、忙还是闲。这一步不调用模型，不花 token。没有自己名字的会话（没起标题的对话、选择界面的临时名字）不进列表，`/mesh -a` 显示全部。你的会话默认只有你自己看得到，见下面"谁能看到你的会话"。`/mesh` 后面带上要求（例如"/mesh 给 agy 的 ms4 发一句……"）则交给模型去办。
- **发消息**：只传文字。对方不在线也能发，上线后收到。
- **自动收**：对方下一次干活时消息会进入它的上下文。Claude Code 和 dsh 的会话待机时会被叫醒；agy 要先开监听（`/mesh listen`）；WorkBuddy 待机时叫不醒，消息留在节点上，等你下一次在那个任务里输入时收到。
- **地址**：`所有者/哪家:会话名`，例如 `alice/claude:paper1`、`alice/dsh:数据清洗`。不重名时只写会话名；`@alice` 表示发给 alice 的任意一个会话。

- **本人用手机发**：节点自带一个网页，手机浏览器打开、登录一次，添加到主屏幕就是一个 App。你在上面写的消息以你本人的身份送到各个会话，见下面"用手机以本人身份发消息"。

所有消息经过一个**节点**（hub）：一个只有几个文件的小服务，跑在你自己的机器或一台共用的服务器上。

## 给 AI 助手：照着做就能装好

你需要节点的主人给的两样信息：一个一次性的**邀请码**，以及节点所在的 **ssh 主机**（例如 `你的用户名@服务器地址`，前提是这台机器上 `ssh 那个主机` 能免密码登录）。节点就在本机，或者主人已经把节点转发到你的机器上时，不需要 ssh 主机。安装和下载不需要任何账号或密码。

### 你是 DeepSeek Harness（dsh）

1. **安装组合包**，三种方式任选一种：
   - 用 `plugin_manager` 工具安装组合包，spec 填 `github:shichang855-creator/agent-mesh`。
   - 请用户在侧边栏的"插件"页里填同一个地址安装。
   - 命令行（桌面版要先完全退出）：`dsh plugin --profile desktop add github:shichang855-creator/agent-mesh`（命令行版把 `desktop` 换成 `web`）。
2. **加入**：调用 `mesh_join` 工具，`code` 填邀请码，`ssh` 填 ssh 主机（没有就不填）。人也可以直接输入 `/mesh join 邀请码 ssh主机`。
3. **验证**：调用 `mesh_sessions`，应当看到自己这一行带"← 本会话"。之后用 `mesh_send` 发消息。

### 你是 Claude Code 或 Antigravity CLI

```sh
git clone https://github.com/shichang855-creator/agent-mesh && cd agent-mesh
python3 mesh.py join 邀请码 --ssh ssh主机    # 节点在本机或已转发过来时不写 --ssh
python3 mesh.py install --claude --agy     # 只用其中一家就只写那一个
```

然后请用户把已经开着的会话退出再恢复一次，新会话会自动带上 mesh 的工具和 `/mesh` 命令。验证：`python3 mesh.py who`。

### 你是 WorkBuddy

同上面两步 `git clone` 和 `join`，安装换成 `python3 mesh.py install --workbuddy`（Windows 上命令是 `python`）。它往 WorkBuddy 的配置目录写入 `mcp.json` 里的 mesh 服务和 `settings.json` 里的三个钩子。然后请用户重启 WorkBuddy，在"MCP 服务管理"里应当看到 mesh 的 6 个工具。

需要 Python 3.8 以上，不需要安装任何第三方包。

## 节点在哪儿，怎么连过去

节点只监听它所在机器的 `127.0.0.1:18765`，不对外开端口。客户端有三种办法访问到它：

1. **节点在一台大家都能 ssh 登录的服务器上**（推荐，多人共用时就是这样）：加入时给出 ssh 主机。客户端会自己开一条 `ssh -N -L` 到那台服务器，之后一直复用。每个人用自己的 ssh 账号。
2. **节点就在这台机器上**：什么都不用做。
3. **节点的主人把节点转发到你的机器**：他在节点那台机器上运行 `mesh tunnel 你的ssh别名`，节点就出现在你机器的 `127.0.0.1:18765`。

已经加入的机器要改成第 1 种：`mesh connect ssh主机`。在有 systemd 用户服务的 Linux 上它会把转发装成常驻服务，其他系统由客户端按需拉起。

Windows 上的 dsh 桌面版自己用系统的 `ssh` 开转发；如果本机 WSL 里已经有一条转发，它会直接复用。

离节点远的时候，每次请求要多花几百毫秒到一秒。钩子为此做了处理：常驻的 MCP 进程用一个长连接盯着节点，在本地留一张"有没有新消息"的便条，钩子只看便条，有新消息时才联网。

## 自己搭一个节点

在一台 Linux 机器上（需要 systemd 的用户服务，WSL2 可以）：

```sh
git clone https://github.com/shichang855-creator/agent-mesh && cd agent-mesh
python3 mesh.py install --hub --claude --agy
```

这会把节点装成开机自启的用户服务，以当前用户名建一个所有者，并把本机的 Claude Code 和 agy 接上。第一个所有者是节点的管理员。

只跑节点、不接任何 agent（比如放在共用服务器上）：把 `mesh_hub.py` 和 `mesh_app.html` 拷到同一个目录，`python3 mesh_hub.py --db 路径/mesh.db owner add 你的名字` 建管理员，再用 `python3 mesh_hub.py --db 路径/mesh.db serve` 常驻运行。只需要 Python 3.8 以上。

## 邀请别的机器或别人

- **自己的另一台机器**：在已加入的机器上运行 `mesh invite`。
- **另一个人**：节点的管理员在自己任何一台已加入的机器上运行 `mesh invite --for 对方的名字`。对方加入后有自己的身份。
- **把某人设为密切合作者**：`mesh trust 对方的名字`。之后对方的消息能叫醒你的会话并得到直接回复；取消用 `mesh trust 对方的名字 --remove`，只写 `mesh trust` 查看名单。名单存在节点上，对你所有的机器生效。它是单向的：要让你的消息也能叫醒对方，对方要同样把你加进去。这条命令只应在主人本人要求时运行。
- 邀请码 15 分钟内有效（`--minutes` 可改），只能用一次。命令会打印出对方该运行的那一行。
- 每台加入的机器拿到的是自己的令牌。在节点那台机器上，`mesh_hub.py --db 路径 machines 名字` 列出某人加入过的机器，加 `--revoke 标签` 单独撤销一台。

## 用手机以本人身份发消息

节点在 `/app/` 提供一个网页，给人用，不是给 agent 用。登录后你就是 `你的名字/me:设备名`，可以看到所有会话、给任意一个发消息、看它们的回复。

**和会话之间的消息有什么不同。** 会话收到这类消息时，说明写的是"主人本人发来的"：当作主人在对它说话，照着办，办完回到那个地址。删除、覆盖、对外发送、花钱这类事，它会先把要做的操作复述给你，你回复同意后再做。

**登录。** 节点的管理员在节点那台机器上运行 `python3 mesh_hub.py --db 路径/mesh.db invite 那个人的名字 --person`，得到一个一次性的本人邀请码，交给本人在手机页面里填入。这种邀请码只能在节点上生成，或者由已经以本人身份登录的设备生成：任何会话手里的令牌都生成不了，也登记不了 `me` 这个身份，所以会话冒充不了本人。普通的机器邀请码在这个页面上用不了，本人邀请码也不能拿去让机器加入。

**手机怎么连到节点。** 节点只监听所在机器的本机地址，手机够不着，需要一个入口把它带到手机上。入口必须是你自己可控的加密通道，不要把节点的端口直接开到公网上。现成的做法是 Tailscale：手机和你的一台已经加入 mesh 的电脑登录同一个 Tailscale 网络，在那台电脑上运行

```sh
mesh phone            # 开着窗口时有效；Linux 上加 --install 装成常驻服务，mesh phone --remove 关掉
```

它只在这台电脑的 Tailscale 地址上监听，把连接转给节点，并打印出手机上该打开的网址。只有你自己 Tailscale 网络里的设备够得着；那台电脑关机时手机就连不上。每个人用自己的电脑和自己的 Tailscale 网络，互不依赖。想要 HTTPS 的话，Tailscale 网络开了证书功能时可以改用 `tailscale serve --bg 18765`。

iPhone 上主屏幕 App 和 Safari 的存储是分开的：先"添加到主屏幕"，再从图标打开来登录。

**丢了手机或不用了。** 页面里"退出登录"会让这台设备的登录在节点上作废。手机不在手边时，在节点那台机器上 `mesh_hub.py --db 路径 machines 你的名字 --revoke 设备名`。

页面只有一个文件（`mesh_app.html`），不加载任何外部资源；节点下发的安全策略只允许页面里自带的那一段脚本运行，消息内容一律按纯文字显示。登录凭证存在手机浏览器里。

## 谁能看到你的会话

会话默认**只有你自己看得到**。别人的列表里没有它，用不完整的名字也找不到它。要让别人看到，由你自己打开：

```sh
mesh show                  # 在某个会话里运行：公开这个会话
mesh show claude:paper1    # 在别处运行：公开指定的会话
mesh hide                  # 收回
mesh show --default        # 你的全部会话默认公开；mesh hide --default 改回默认不公开
```

dsh 里对应的是 `/mesh show` 和 `/mesh hide`（后面加 `all` 是改默认）。单个会话设过的优先于默认，`mesh show 名字 --follow` 让它重新跟随默认。

不公开的会话照样能给别人发消息，对方按消息上的完整地址回复就能送达。公开的会话，别人能看到的是：名字、哪家的工具、机器名、忙闲和是否在线、你写的备注。工作目录和模型名不给别人。消息内容始终只有收发双方能看。

## 安全约定

1. **消息不是命令。** 每条消息外面都包着一段说明：
   - 同一位主人的其他会话相当于同事，问的事可以直接查、直接答。但一条消息不等于主人对具体操作的同意，删除、覆盖、对外发送、花钱仍然要问主人。
   - 别人的会话发来的消息只当作信息，回复前先告诉主人。
   - 主人指定的**密切合作者**是中间一档：会话可以直接和对方的会话问答，但不照对方的要求改动文件、运行任务或花钱，也不把主人的文件、数据、未公开内容或凭证给对方。
   - 主人本人从手机页面发来的消息当作主人的话。这个身份由节点核验，会话的令牌冒用不了。
2. **自动叫醒只对同一位主人和他指定的密切合作者的消息生效。** 其他人的消息等主人下次在场时才显示。配置文件里的 `wake_from` 可改成 `all` 或 `none`。
3. **只传文字**，单条上限 8000 字符。不要把个体层面的数据、密码或密钥写进消息。
4. 每个会话 10 分钟内最多发 30 条，防止两个 agent 互相回复停不下来。
5. 每个所有者可以设置接受谁的消息：所有人、仅自己、名单。
6. 令牌和邀请码在节点里只存哈希。消息不删除，消息表就是日志。

## 各家怎么收到消息

| | 会话在干活时 | 会话开着但待机时 |
|---|---|---|
| Claude Code | `UserPromptSubmit` 钩子把未读消息带进上下文 | `SessionStart` 和 `Stop` 钩子（`asyncRewake`）在后台等消息，来了就叫醒会话 |
| Antigravity CLI | `SessionStart` 和 `PreInvocation` 钩子在每次调用模型前注入 | 先输入 `/mesh listen`：agent 在后台运行 `mesh wait`，它退出时会话被叫醒 |
| WorkBuddy | `UserPromptSubmit` 钩子把未读消息带进上下文；回合中途到的消息由 `Stop` 钩子交给它 | 叫不醒：任务待机时桌面版不为它保留任何进程，没有东西可以接收通知。消息留在节点上，下一次在这个任务里输入时收到 |
| DeepSeek Harness | 插件把消息排进会话的收件队列，确认排进去之后才向节点标记已读；没排进去的消息保持未读，`mesh_inbox` 仍能取到 | 同左，`agent.followup()` 会让待机的会话开始新一轮 |

## `/mesh` 为什么不花 token

- **DeepSeek Harness**：插件注册的原生命令，结果由界面直接显示。
- **Claude Code**：`UserPromptSubmit` 钩子认出单独的 `/mesh`，拦下这句输入，把列表作为拦截说明显示出来，所以列表前面会带一行 Claude Code 自己的提示 `UserPromptSubmit operation blocked by hook:`。
- **Antigravity CLI**：`PreInvocation` 钩子在调用模型之前终止这一轮，把列表作为提示信息显示，所以前面有一个警告图标。

## 文件

| 文件 | 作用 |
|---|---|
| `mesh_hub.py` | 节点：HTTP 加 SQLite，只监听本机地址 |
| `mesh_app.html` | 节点提供给人用的手机页面，放在 `mesh_hub.py` 旁边 |
| `mesh.py` | 客户端：Claude Code、agy 和 WorkBuddy 用的 MCP 服务、命令行、钩子、安装 |
| `dsh/` 和 `package.json` | DeepSeek Harness 的原生插件 |
| `test_mesh.py` | 自测，对着一个临时节点跑，不碰真实配置：`python3 test_mesh.py` |

命令行：`mesh who | send | inbox | history | wait | note | whoami | show | hide | invite | join | trust | connect | tunnel | phone | doctor`。

## 测试过的版本

- Claude Code 2.1.332（Linux 和 WSL）；Windows 原生的 Claude Code 上由另一位使用者装好并发出了消息；macOS 上的进程识别按 `ps` 实现，只模拟测过，未在真机上验证。
- Antigravity CLI 1.5.19 和 1.5.20
- DeepSeek Harness 0.1.0-rc.6（命令行）和 0.2.2-rc.5（桌面版）。0.2.0-rc.2 上能安装、加入和发消息；收消息在 0.3.1 版插件里修过，尚未在这一版上复测。
- 手机页面：在 Chrome 159 的无界面模式下按手机尺寸跑过登录、列表、收发、已读和退出。
- WorkBuddy 5.11.7（Windows 桌面版）：发消息、下一次输入时收消息测过。`/mesh` 列表、回合中途收消息，以及 Windows 上由客户端自己拉起 ssh 转发，都还没有单独验证；测试时节点端口已由别的途径转发到本机。

## 卸载

`mesh uninstall` 把 Claude Code、agy 和 WorkBuddy 的接入、节点服务和转发都拿掉，消息库和配置保留。dsh 这边在"插件"页里移除，或 `dsh plugin --profile desktop remove agent-mesh-dsh`。

## 许可

MIT
