# agent-setup

为当前用户安装和配置 Oh My Pi（OMP），从 1Password Environment 导入密钥，并通过 [llm-router v0.1.0](https://github.com/xpluspro/llm-router/releases/tag/v0.1.0) 在多个渠道间切换。主会话与子代理默认使用可用的最新 Astra，方案讨论时可手动切换到 Neon。

[版本说明](https://github.com/xpluspro/agent-setup/releases/tag/v0.1.0) · [路由扩展文档](https://github.com/xpluspro/llm-router/blob/v0.1.0/smart-provider/README.md) · [MIT 许可证](LICENSE)

## 安装 v0.1.0

适用于 Linux、WSL 和 macOS。请准备 Bash、Git、curl、tar、Python 3.8+ 和可写的 HOME。缺少 PyYAML 时，安装器会尝试用 pip 安装。首次授权需要能读取目标 Environment 的 1Password 服务账户令牌。

```bash
git clone --branch v0.1.0 --recurse-submodules https://github.com/xpluspro/agent-setup.git
cd agent-setup
./setup
./auth
```

`./setup` 安装 OMP 并写入模型配置。`./auth` 从指定的 1Password Environment 导入下表中的密钥；其中 `MICU_GPT_CHEAP_API_KEY`、`CCTQ_GPT_API_KEY` 和 `MICU_GPT_API_KEY` 必填，其他密钥可稍后补上。服务账户令牌可在隐藏输入提示中粘贴，或通过 `OP_SERVICE_ACCOUNT_TOKEN` 提供。也可运行 `./auth 环境ID` 来指定 Environment。

完成后，在新终端直接输入：

```bash
omp
```

如果希望留在当前 Bash，运行 `exec bash` 刷新启动配置。API Key 轮换后再运行一次 `./auth`。

## 路由、容错和费用

| 优先级 | OMP provider | 分组 | 1Password 变量 | 倍率 |
|---|---|---|---|---:|
| GPT 1 | micu-cheap | MICU cheap | MICU_GPT_CHEAP_API_KEY | 0.2× |
| GPT 2 | cctq | CCTQ cheap | CCTQ_GPT_API_KEY | 0.2× |
| GPT 3 | cctq-exp | CCTQ exp | CCTQ_GPT_EXP_API_KEY | 0.3× |
| GPT 4 | micu | MICU vip_2 | MICU_GPT_API_KEY | 0.5× |
| Gemini 1 | 4zapi | 4Z API | FOURZAPI_API_KEY | — |

`./setup` 安装仓库固定版本的 [smart-provider 扩展](https://github.com/xpluspro/llm-router/blob/v0.1.0/smart-provider/README.md)。首次授权同步生成 `channels.json`，之后启动读取本地目录，超过六小时后台更新，也可在 `/router` 手动刷新；目录暂时不可用时可复用上次发现的模型。

- **默认模型**：`default`、`plan`、`slow`、`smol` 和所有子代理（`task`、`reviewer`、`security-reviewer`、`scout`、`sonic`）统一使用 GPT 渠道目录中版本最新的 Astra（如 `router/gpt-6.3-astra`）。只有所有 GPT 渠道都没有 Astra 时才回退到最新的 Sol；两者都没有时无法配置默认模型。
- **方案探讨**：`models.yml` 和 `channels.json` 仍保留 `4zapi` 渠道及其目录中的 `gemini-4-neon`，可按需切换到 `router/gemini-4-neon`。

扩展按表中优先级选择支持当前模型的可用渠道。首个有效输出前失败时，改用下一条支持同一模型的渠道；已有输出后若出错，直接报告错误，不重放请求。每次请求都按优先级重新选择渠道。

输出中断或达到长度限制后，扩展可以另发消息请求模型继续，默认最多连续 3 次。重试与续跑都可能产生额外费用。高价渠道默认允许，可在设置中关闭。

## 在 /router 查看用量和调整渠道

状态栏按渠道合并当前会话中主代理和同进程子代理的用量。例如 `● micu-cheap $5.73 32次/186k 1.2s 36t/s` 表示该渠道正在出流，余额为 5.73 美元，已发起 32 次生成请求，累计约 18.6 万 token。最后两项是首字延迟和解码速度。

- **请求与出流**　每次发起生成请求计一次，包含重试和故障切换。收到首个有效输出后才计一次出流。用量页分别展示两项计数。
- **Token**　仅累计上游报告的用量，包含缓存。`+?` 表示有请求缺少用量数据。`/clear` 清零会话统计。
- **渠道**　`⚠` 标记高价渠道。重新发现会按模型保留仍存在渠道的手动排序和启停状态。重启后恢复默认顺序和启停状态。

`/router` 用 Tab 切换渠道、设置和用量。大写 `R` 强制刷新全部账户余额（间隔 5 秒），小写 `r` 仍参与筛选。输入名称筛选，Enter 启停或解锁，左右调序；设置页左右修改。上下文上限重启生效，流式空闲超时（关闭/60/180/300 秒，默认 180）与自动续跑上限（关闭/1/3/5 次，默认 3）自动保存。主动 Esc 不续跑，其他调整仅本进程有效。

## 渠道配置

内置渠道统一在 `cap-context.py` 的 `RELAYS`、`SERVICES`、`FILTERS` 定义。修改后运行 `python3 cap-context.py --export` 生成 Windows 的 `models.yml` 和子模块独立配置 `channels.agent-setup.json`。安装和刷新不依赖这两个快照。

自定义渠道：在本机 `models.yml` 的 `providers` 下用 YAML 块映射按模板添加一个渠道，标头写成 `  relay-name: # router`（高价用 `# router expensive`），`apiKey` 填环境变量名。保存后在设置页重新发现。自定义渠道按文件顺序附加，未标记的第三方渠道不会加入。

余额不足时，共用同一密钥环境变量的渠道会一起暂停。充值后在 `/router` 选中渠道并选择“充值解锁”，下次请求即可使用。遇到 429 限流时，扩展会遵循上游的 `Retry-After`，冷却到期后渠道即可参与下一次请求。

## 费用估算

下表列出上游的参考单价。虚拟 provider 当前使用零价元数据，核对实际开销时请查上游账单。按 2026-12-09 核对的公开标准档，`gpt-6-astra` 每百万 token 的估算为：
| 路由 | 输入（元） | 输出（元） | 缓存读（元） | 缓存写（元） |
|---|---:|---:|---:|---:|
| CCTQ Codex-Plus、MICU 便宜档 | 2.00 | 10.00 | 0.20 | 2.50 |
| CCTQ exp | 3.00 | 15.00 | 0.30 | 3.75 |
| MICU vip_2 | 5.00 | 25.00 | 0.50 | 6.25 |

本地估算使用已核对的基础价 × 分组倍率；为了适配 OMP 的美元显示，默认按 7 元折算 1 美元，可用环境变量 `OMP_CNY_PER_USD` 调整。费率快照未收录的模型使用 OMP 已知目录价估算；缺少目录价时费用可能缺失。阶梯价、账户优惠、缓存是否真正命中及站点调价都会影响实际扣款。[CCTQ 公开价目](https://www.cctq.ai/api/pricing) · [CCTQ 阶梯计价](https://www.cctq.ai/api/ratio_config) · [MICU 基础倍率](https://www.micuapi.ai/api/ratio_config) · [MICU 分组计价说明](https://docs.micuapi.ai/start/models)

## 从旧版本升级

在已有仓库中运行以下命令切换到发布版本。请先保存本地源码改动。

```bash
git fetch origin --tags
git checkout v0.1.0
git submodule update --init --recursive
./setup
```

已有授权时，打开新终端运行 `omp` 即可。轮换密钥时再执行 `./auth`。升级会保留自定义渠道、上下文上限和续跑偏好，补齐缺失的内置渠道。若同名渠道的地址、协议或认证配置冲突，按提示合并后重试。

## 模型上下文

自动发现模型，按各渠道 `/models` 明确声明的窗口设置预算；未声明时用 272,000，不采用 OMP 补齐值。查询失败时沿用上次预算。默认所有受管模型上限为 272,000。用 `OMP_CONTEXT_CAP=0 omp` 临时关闭上限，或 `export OMP_CONTEXT_CAP=0` 后启动；`unset OMP_CONTEXT_CAP` 后重新启动恢复上限。关闭时不推测未知窗口，同一模型跨渠道取最小预算。实际计费取决于发送的 token 和中转站费率。

## 用 curl 安装 main 分支

以下命令跟随主分支更新。需要复现 v0.1.0 时，请使用文首的 Git 安装步骤。

```bash
curl -fsSL https://raw.githubusercontent.com/xpluspro/agent-setup/main/setup | bash
~/.omp/auth
```

若 raw 地址返回 404，使用有仓库读取权限的 Git 身份 clone。需要 Bash、curl、tar、Python 3.8+、PyYAML 6（缺少时 setup 尝试通过 pip 安装到 `~/.omp/yaml-deps`） 和可写的 HOME。Alpine 的 OMP 还需 libstdc++ 和 libgcc。

## 授权和本地存储

服务账户令牌只在本次导入进程中使用。结束时脚本清除自己的令牌变量并删除临时配置和本次下载的 CLI。令牌本身仍有效，如需撤销，请在 1Password 中操作。[1Password 服务账户说明](https://developer.1password.com/docs/service-accounts/get-started/)

导入的 API Key 以明文保存在当前用户的 `~/.omp/agent/.env`（权限 `0600`）。以后 OMP 从该文件读取，启动时无需访问 1Password。已有的其他 .env 配置会保留；指定 `PI_CODING_AGENT_DIR` 时使用对应目录。[OMP 配置说明](https://github.com/can1357/oh-my-pi/blob/main/docs/providers.md)

原生 Windows 先运行 `python -m pip install PyYAML==6.0.2`。Windows 的 `omp-1p.ps1` 是旧的运行时注入入口，须先设置 `OMP_OP_VAULT` 和 `OMP_OP_ITEM` 指定自己的保险库与条目。Windows 上要使用以上一次性导入流程，可在 WSL 中运行。
