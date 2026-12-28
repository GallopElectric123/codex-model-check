# Codex 模型检查

在 Windows 上发一条独立的测试消息，对照**请求时、服务端开始响应时、响应完成时**的模型标识和推理档位。可以双击打开桌面窗口，也可以把这个仓库装成 Codex Skill。

[下载 ZIP](https://github.com/GallopElectric123/codex-model-check/archive/refs/heads/main.zip) · [安装 Skill](#安装-codex-skill) · [命令行](#命令行) · [常见问题](#常见问题)

![Codex 模型检查窗口，展示模型和档位选择、检测按钮和三个阶段的对照表](docs/preview.png)

> **读数范围**　一次检测只反映这条新请求收到的服务端信息。工具无法追溯之前的对话、查看内部账号标记，或验证后台实际分配的算力。模型名称相同也不能保证每次回答质量相同。

## 快速开始

准备 Windows、带 Tkinter 的 Python 3.11 或更高版本，以及已用 ChatGPT 账号登录的官方 Codex 桌面端。模型检测需要本机存在可读取的 Codex 登录文件。建议先阅读[隐私说明](#隐私与限制)。

1. 下载并解压 ZIP，或使用 Git 克隆仓库。
2. 在包含 `README.md` 的目录打开 PowerShell，安装依赖并启动窗口。

```powershell
py -3 -m pip install -r requirements.txt
py -3 -B -X utf8 .\scripts\codex_model_check.pyw
```

3. 对照桌面端当前对话，确认窗口里的模型和推理档位。点击 **一键检测模型**。这会发送一条要求只回复 `OK` 的测试消息，使用少量额度。

以后可直接双击 [scripts/codex_model_check.pyw](scripts/codex_model_check.pyw)。如果使用虚拟环境，请用同一环境的 `python.exe` 安装依赖并启动脚本。

### 怎样读结果

| 结果 | 含义 | 建议 |
| --- | --- | --- |
| **一致** | 开始和完成两个阶段都返回了与请求相同的模型和档位 | 如果仍感觉质量下降，可以用同一段需求和相同测试用例做对照 |
| **有差异** | 有已返回的模型标识或档位与请求不同 | 看高亮字段。模型别名或版本后缀也可能造成差异 |
| **待核实** | 连接失败、响应中断或缺少必要字段 | 根据界面提示处理。缺字段无法证明换模 |

**用量与设置** 仅查询常规用量和安全设置提醒。**检查换模通知** 会另开临时会话，发送一条简短消息，观察该轮是否收到换模或补充验证通知。这两个入口使用本机官方 Codex App Server。通知检查和模型检测是两次独立操作。

## 安装 Codex Skill

仓库根目录包含 [SKILL.md](SKILL.md)、[agents/openai.yaml](agents/openai.yaml) 和检测脚本。安装上面的 Python 依赖后，在 PowerShell 执行以下命令。若目标目录已存在，先检查原有内容，避免覆盖。

```powershell
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$destination = Join-Path $codexHome 'skills\codex-model-check'
git clone https://github.com/GallopElectric123/codex-model-check.git $destination
```

没有 Git 时，也可以把解压后的项目文件夹改名为 `codex-model-check`，放到上面的目标位置。确保 `SKILL.md` 直接位于该文件夹下。重新打开 Codex 后，试试以下任一指令。

```text
$codex-model-check 只看本机默认模型和推理档位，不联网。
$codex-model-check 实测一次，比较请求和服务端返回的模型、推理档位。
$codex-model-check 只查看用量和安全设置提醒。
```

## 命令行

从仓库根目录运行。默认模型来自本机 Codex 配置或预设值，可能与当前对话不同。先用 `--local` 查看可选项。

```powershell
py -3 -B -X utf8 .\scripts\codex_model_check.pyw --local
```

| 参数 | 用途 | 新增测试消息 |
| --- | --- | --- |
| `--local` | 离线显示默认模型、推理档位及本机缓存中的选项 | 0 |
| `--console` | 查询用量与安全设置提醒 | 0 |
| `--model` | 以 JSON 输出单次模型对照结果 | 1 |
| `--once` | 在官方临时会话中检查换模及补充验证通知 | 1 |

可为 `--model` 或 `--once` 追加 `--target` 和 `--effort` 临时覆盖本次选择。以下命令仅适用于本机列表里包含该组合的情况。

```powershell
py -3 -B -X utf8 .\scripts\codex_model_check.pyw --model --target gpt-6.3-astra --effort xhigh
```

模型检测读取同一条流中的 `response.created` 和 `response.completed`。JSON 里的 `returned.start` 和 `returned.end` 均按 `[模型标识, 推理档位]` 排列。退出码 `0` 表示一致，`1` 表示字段有差异，`2` 表示无法完成核对或输入参数有误。

## 隐私与限制

- 模型检测从 `CODEX_HOME` 或默认的 `~/.codex` 读取配置及 `auth.json` 中的访问凭据，直接向 `https://chatgpt.com/backend-api/codex/responses` 发起请求，使用系统代理设置并校验 TLS 证书。凭据不会发往本项目作者的服务器。
- 请求仅包含固定测试文本和模型参数，不附带聊天记录或项目文件。模型检测不会刷新或写回凭据，也不把原始响应、账号 ID 或请求头写入报告。仅点击 **复制结果** 后才会把摘要放入剪贴板。
- 工具不轮询。初次 TLS 握手在发出模型请求前意外中断时，最多再尝试连接一次。已经发出请求后，模型检测不会自动重发。
- 本项目是独立的社区工具。它依赖 Codex 客户端接口和本机登录格式，客户端升级、登录方式或接口变化都可能影响检测。

## 常见问题

| 现象 | 处理办法 |
| --- | --- |
| 双击没反应，或缺少 `requests` | 用快速开始中的两条命令查看报错。确认安装和启动使用同一个 Python 环境 |
| 找不到登录信息，或返回 401 / 403 | 在官方客户端检查登录及模型可用性。若凭据仅存放在系统钥匙串中，本工具可能无法读取。不要导出或分享凭据 |
| 提示 TLS 握手中断 | 检查网络、代理或服务状态。不要关闭证书校验 |
| 429 或响应不完整 | 检查额度与服务状态，稍后手动复测 |
| 用量入口找不到 Codex | 先打开 Windows 上的官方桌面端。此入口使用其随附的 `codex.exe`，不同安装方式可能不受支持 |

## 测试与来源

测试使用模拟事件和临时配置，不需要真实登录，也不会向模型发送消息。

```powershell
py -3 -B -X utf8 -m unittest discover -s tests -v
```

单次检测逻辑改编自 [YueDongSun / Codex State Monitor](https://github.com/YueDongSun/codex_state_monitor)，保留了[上游 MIT 许可声明](THIRD_PARTY_NOTICES.md)。这里增加了完成事件与推理档位的对照，并保留独立的官方通知检查入口。

参阅 [OpenAI 响应流事件](https://developers.openai.com/api/reference/resources/responses/streaming-events) 与 [Codex App Server 协议](https://developers.openai.com/codex/app-server/)。
