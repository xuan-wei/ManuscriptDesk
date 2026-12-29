# Manuscript Desk

Manuscript Desk 是一个自托管、多用户的期刊稿件管理面板，可用于追踪投稿状态、保留历史记录、合并跨期刊投稿历程，并通过受控的浏览器自动化更新稿件信息。

> Manuscript Desk 是独立的社区项目，与 Clarivate、ScholarOne、Aries Systems 或 Editorial Manager 均无隶属、授权、背书或赞助关系。

## 发布状态

当前版本为 `0.1.0`，属于 Alpha 测试版。在录入真实期刊账号、凭据或稿件数据前，建议先使用模拟数据演练部署、备份和恢复流程。

[界面与用法](#界面与用法) · [Docker 快速部署](#使用-docker-快速部署) · [备份原则](#备份原则) · [本地开发](#本地开发)

## 界面与用法

以下截图来自当前版本的演示环境。账号、期刊、稿件和运行记录均为模拟数据。

### 稿件工作台

一篇论文一行。点击「有新状态」集中查看未确认的变化，或点击行内的 **NEW** 直接打开对应投稿。查看不会自动确认。点击表头排序，用「显示列」选择需要的字段，偏好按用户保存在当前浏览器中。

![稿件工作台：按最近投稿排序，突出两篇有新状态的论文](docs/images/all-manuscripts.png)

| 时间字段 | 表示什么 |
| --- | --- |
| 状态变化（Updated） | 当前连续状态的起始时间。优先使用有效的决定日期或状态日期；本版本首次审稿状态缺少独立日期时，以该版本投稿日估算并标 `*`，其他情况使用首次观测时间。 |
| 上次查到（Last Checked） | 最近一次从期刊系统查到该稿件当前版本的时间。期刊查询成功但未返回该稿件时，保留旧状态和时间，并标注「未返回」。 |
| 最近投稿 | 最近一次提交稿件或修回版本的日期。默认按此列降序排列，可在「显示列」中打开。 |

ScholarOne 的未提交草稿和共同作者列表中的草稿不会作为正式投稿导入。`draft` 与 `Draft (稿号)` 是占位标识，正式稿号和修回版本单独保留。系统不会删除期刊网站上的草稿。

手机上默认显示精简列，点击行可查看详细时间。`Submission Transferred` 归入 `Reject` 子类，不计入进行中。

### 论文详情与横向时间轴

点击稿件行，在弹窗中查看各版提交、审稿与决定节点。横轴按实际日期间隔排列。下图的示例经历了两轮修回，从首次投稿到接收共 471 天。

![论文详情：横向时间轴展示三次提交、大修、小修和接收](docs/images/status-timeline.png)

### 期刊更新队列

在「更新与通知 → 期刊更新」中，可以更新单刊、勾选多刊，或选择全部、进行中、标星。后两项只查询含相应可见稿件的启用期刊，也会同步该刊返回的其他稿件。

- **并发设置**：在期刊更新页设置自己的总并发、ScholarOne 和 Editorial Manager 并发上限。选择「跟随系统」可沿用管理员配置。保存后不打断正在查询的期刊，也不会启动新查询。
- **随时追加**：先选 A、B，再选 B、C，只新增 C。有空位就开始查询，没有空位时显示排队顺序。
- **同轮去重**：全部更新后再点 A，不会重复提交。排队中、查询中和本轮已完成的期刊都算已加入。整轮结束后可重新发起。
- **跨入口复用**：同一账号的手动更新、定时任务、快捷指令和失败重试共用一个队列。不同账号相互隔离。进度保存在 SQLite 中，关闭页面不会取消任务。

下图中，10 刊已有 2 刊成功、3 刊正在更新、5 刊排队。「并行 3 / 3」表示当前账号正在查询 3 刊，演示服务的并发上限为 3。新部署默认每个账号 ScholarOne 和 Editorial Manager 各并行 3 刊，可在「并发设置」按平台调至各 6 刊，合计不超过系统上限 12 刊。ScholarOne 默认错峰 4 秒。[配置并行上限与引擎](docs/configuration.md#worker-约束)。

![期刊更新队列：逐刊查看进度、耗时、排队位置和上次查询结果](docs/images/journal-queue.png)

<details>
<summary>查看手机端更新队列与快捷指令说明</summary>

手机端也可以勾选期刊、追加更新和查看进度。另可在「快捷指令」生成 Star、Update Star、Working 和 Update Working 链接，分别查看或更新标星、进行中稿件。快捷页显示标题前 20 个字符，并区分 Updated 与 Last Checked。链接内含访问令牌，请勿公开分享。

<img src="docs/images/queue-mobile.png" width="320" alt="手机端期刊更新：范围选择、并发数量和逐刊进度">

</details>

### 按期刊选择浏览器引擎

管理员在「系统设置 → 浏览器引擎」设置全局默认值和各投稿系统的引擎、最大并发、间隔。普通用户在「期刊配置 → 编辑」选择跟随系统默认或为单刊指定 Selenium / Playwright。单刊指定优先，排队中的期刊在开始查询时读取配置；已开始的查询和自动重试不切换引擎。修改设置无需重启服务。

「期刊更新」显示当前执行引擎。在「最新运行」或「运行日志」展开「逐刊引擎与耗时」，可对照每刊的引擎、总用时（包含自动重试等待）和结果。旧记录不会根据现在的设置猜测当时的引擎。

### 运行记录与失败重试

「最新运行」分别显示最近一次期刊更新和邮件通知。「运行日志」可按类型和结果筛选最近 50 条记录。下图中 5 刊有 4 刊成功，点击「重试失败期刊」只会重新查询剩余 1 刊，不会重发邮件。

![运行日志：查看登录超时、自动重试次数与单刊重试入口](docs/images/run-history.png)

ScholarOne 每次登录确认最多等待 30 秒。登录页暂时不可用、表单或登录结果等待超时等临时故障，最多用新浏览器会话自动重试一次。明确拒绝登录、需要人工验证或无法判定原因的认证失败不自动重试。单刊失败不触发账号冷却，也不跳过其他期刊。遇到 HTTP 403、429 或人工验证时停止该刊尝试，请按网站提示处理。

### 跨期刊投稿历程

可从独立投稿加入已有历程，也可从历程中添加投稿。支持多选合并、移动和拆分。保存前可以按各次首次投稿日预览顺序，未知日期排在最前。整条隐藏的历程需先恢复。保存后可在当前页撤销一次分组；若其他操作已修改成员，系统会拒绝覆盖。撤销恢复成员关系，不保证恢复已解散历程的原链接。

![添加投稿：按标题搜索并预览三次跨期刊投稿的顺序](docs/images/submission-journey.png)

<details>
<summary>定时任务与邮件通知</summary>

在「定时任务」安排期刊更新和邮件通知，选择系统发送通道或个人 SMTP。邮件可按全部、标星或进行中稿件发送，“仅新变化”只发送本任务尚未通知、且在稿件列表仍为 NEW 的状态。任务创建时建立基线；原始页面空格、换行和重复抓取不会触发发信。邮件中的“标记为已读”只处理本次未读状态，不覆盖之后的新状态或修回版本。

邮件主题直接写明有新状态的稿件数。新状态卡片展示同刊同稿上一个不同的状态、当前状态和系统首次发现本次状态的时间（使用邮件任务时区）。有编辑信息时显示 SE 或 DE 及变动，无法确认角色时仅标为「负责编辑」。仅编辑信息变化不会触发额外邮件。

![定时任务：每日更新、工作日状态摘要和邮件发送通道](docs/images/automation.png)

</details>

<details>
<summary>期刊配置</summary>

在「设置 → 期刊配置」添加 ScholarOne 或 Editorial Manager 期刊，检查投稿系统、登录账号、凭据配置和启用状态。每位用户独立管理自己的期刊和凭据。

在添加或编辑期刊时，输入自定义标签（例如 A、B、C 或重点关注），按回车或点「添加」，也可以直接点选已有标签。每刊最多 20 个标签，每个最多 32 个字符。保存后可在期刊配置、稿件列表和期刊更新页按标签筛选。期刊更新页筛选后，全部、进行中、标星和全选都只针对匹配的已启用期刊，不改变定时任务。

在「登录账号与凭据」列点击「查看密码」，每次需输入当前 Manuscript Desk 登录密码，仅可查看本人保存的该刊密码。30 秒后、关闭弹窗或切换到其他标签页时会清除页面中的密码。复制到系统剪贴板的内容不会自动清除。请只在可信设备上通过 HTTPS 使用，勿共享屏幕或导出网络请求记录。

![期刊配置：不同投稿系统的账号、凭据状态与启用操作](docs/images/journal-config.png)

</details>

## 使用 Docker 快速部署

环境要求：

- Linux
- Python 3.10 或更高版本
- Docker Engine
- Docker Compose 插件

部署数据应保存在源码仓库之外。首次启动后由管理员邀请其他用户，各用户的稿件、期刊、任务与快捷指令相互隔离。

```bash
git clone https://github.com/xuan-wei/ManuscriptDesk.git
cd ManuscriptDesk

python scripts/init_deployment.py /srv/manuscript-desk \
  --public-base-url https://desk.example.com \
  --admin-email admin@example.com

cd /srv/manuscript-desk
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

请将以下参数替换为自己的配置：

- `https://desk.example.com`：用户最终访问系统的 HTTPS 地址。
- `admin@example.com`：首位管理员的邮箱地址。
- `/srv/manuscript-desk`：私有部署目录，可按实际情况调整。

初始化脚本会自动生成：

- 三个相互独立的应用密钥；
- 一个高强度的一次性管理员密码；
- Docker Compose 配置；
- 私有环境变量文件；
- 数据、密钥和备份目录。

首次启动后，从以下文件读取管理员登录信息：

```text
/srv/manuscript-desk/bootstrap.txt
```

使用管理员账号成功登录后，执行：

```bash
python /path/to/ManuscriptDesk/scripts/finalize_bootstrap.py \
  /srv/manuscript-desk

cd /srv/manuscript-desk
docker compose up -d
```

该命令会删除一次性明文密码和初始化资料，并关闭空数据库自动创建功能，避免数据目录意外丢失后静默生成一个全新系统。

服务默认监听：

```text
127.0.0.1:8008
```

如需远程访问，请在服务前配置 HTTPS 反向代理。仅进行本机测试时，可以使用：

```bash
--public-base-url http://127.0.0.1:8008
```

此模式会关闭安全 Cookie，仅适合本机演练，不适合远程公开部署。

更多说明：

- [Docker 部署](docs/docker-deployment.md)
- [反向代理](docs/reverse-proxy.md)
- [备份与恢复](docs/backup-restore.md)
- [版本升级](docs/upgrading.md)
- [配置说明](docs/configuration.md)

## 源码与私有数据边界

本 Git 仓库只包含可公开发布的源码。以下内容不得放入 Git：

- 生产数据库以及 SQLite WAL/SHM 文件；
- SecretStore 数据和长期密钥；
- 真实的 `production.env`；
- 期刊账号或密码；
- Shortcut Token；
- 浏览器配置文件、运行日志，以及任何包含真实、未脱敏数据的截图；
- 未公开稿件数据；
- 生产备份。

推荐结构：

```text
ManuscriptDesk/              # 从 GitHub 克隆的公开源码
/srv/manuscript-desk/
├── compose.yml              # 私有 Docker Compose 配置
├── production.env           # 私有环境变量
├── data/                    # 数据库、SecretStore 和长期密钥
└── backups/                 # 数据库与 SecretStore 配对备份
```

只有源码目录属于 Git。初始化脚本会拒绝在源码 Git 工作树内创建部署状态，也不会覆盖一个非空的部署目录。

## 备份原则

Manuscript Desk 的业务状态由以下两部分共同组成：

1. SQLite 数据库；
2. 与该数据库匹配的动态 SecretStore。

两者必须成对备份和恢复。不要直接复制正在运行的 SQLite 数据库文件，因为数据库可能处于 WAL 模式。请使用项目提供的 `scripts/backup_state.py` 在线备份脚本。

长期应用密钥也必须单独安全保存，但不得上传到 Git。

## 本地开发

需要 Python 3.10 或更高版本：

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
pytest -q
```

支持以下启动方式：

```bash
python -m manuscript_desk --port 8008
```

或：

```bash
manuscript-desk --port 8008
```

应用启动时需要：

- 三个分别包含至少 32 字节随机内容的独立密钥；
- 一个可写的 SecretStore 目录；
- 一个已有数据库，或者明确启用首次空数据库创建。

具体配置请参阅 [`.env.example`](.env.example) 和 [`docs/configuration.md`](docs/configuration.md)。

## 安全模型

- 所有租户数据访问均绑定 `owner_user_id`。
- 数据库会话只保存哈希值。
- 本站登录密码使用 Argon2id 哈希。期刊密码由 SecretStore 独立保存；查看时需重新验证本站密码。验证尝试受限流保护，审计记录不包含密码。
- Cookie 登录状态下的修改操作均受 CSRF 保护。
- 原始 Shortcut Token 保存在 SecretStore 中，SQLite 只保存 Token 哈希及必要元数据。
- 期刊凭据仅会提交到经过严格验证的投稿系统来源。
- 数据库和动态 SecretStore 必须配对备份与恢复。
- 当前内嵌调度器部署仅支持一个 Web Worker：

```text
WEB_CONCURRENCY=1
```

如需报告安全问题，请按照 [`SECURITY.md`](SECURITY.md) 中的流程私下提交。报告中不得包含真实凭据、Token、未公开稿件内容或数据库文件。

## 许可证

本项目采用 MIT License，详见 [`LICENSE`](LICENSE)。
