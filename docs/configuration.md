# 配置说明

Docker 部署应使用 `scripts/init_deployment.py` 和脚本生成的私有 `production.env`，详见 [Docker 部署](docker-deployment.md)。下面说明相同的应用环境变量，也适用于非容器开发环境。

Manuscript Desk 从环境变量读取配置。真实环境文件必须保存在源码仓库之外，并设置为 `0600`。

## 必需的状态配置

- `MANUSCRIPT_DESK_DB_PATH`：SQLite 数据库路径。应挂载数据库所在目录，而不是只挂载 `.db` 文件，以便 WAL 和 SHM 辅助文件正常工作。
- `MANUSCRIPT_DESK_SECRET_ROOT`：可写的 SecretStore 数据目录，权限应为 `0700`。
- `MANUSCRIPT_DESK_OTP_KEY_FILE`：邮箱验证码 HMAC 长期密钥文件。
- `MANUSCRIPT_DESK_RATE_LIMIT_KEY_FILE`：限流标识 HMAC 长期密钥文件。
- `MANUSCRIPT_DESK_CAPTCHA_KEY_FILE`：验证码签名长期密钥文件。
- `MANUSCRIPT_DESK_PUBLIC_BASE_URL`：由管理员控制的 HTTPS origin，用于应用生成的链接。

三个长期密钥文件必须相互独立，每个至少包含 32 字节随机数据，并以只读方式挂载。不要复用同一个值。

## 首次安装

只有在数据目录确实为空时，才可设置：

```text
MANUSCRIPT_DESK_CREATE_EMPTY_DB=1
```

初始管理员用户名、邮箱和密码文件必须成套配置。优先使用密码文件，不要把明文密码直接写入 Compose 或命令历史。

管理员账号创建且首次登录成功后，运行：

```bash
python scripts/finalize_bootstrap.py /srv/manuscript-desk
```

该脚本会删除部署根目录中的 bootstrap 明文记录，以及 `data/secrets/bootstrap` 中的初始密码文件，并关闭空数据库自动创建。

## Web 与 Cookie

- `MANUSCRIPT_DESK_PUBLIC_BASE_URL` 必须是 origin，不应包含路径、查询参数、片段或用户信息。
- 生产环境应使用 HTTPS，并设置 `MANUSCRIPT_DESK_COOKIE_SECURE=1`。
- 仅本机开发环境可使用 HTTP 和 `MANUSCRIPT_DESK_COOKIE_SECURE=0`。
- 默认监听地址应保持 `127.0.0.1`；如需远程访问，推荐通过同机 HTTPS 反向代理暴露。

## Worker 约束

必须设置：

```text
WEB_CONCURRENCY=1
```

当前调度器和自动化队列 Worker 嵌入 Web 进程。Schema fencing 能提高任务领取正确性，但并不意味着系统支持多 Web Worker 或多个生产调度器。

### 混合引擎

| 投稿系统 | 初始引擎 | 默认 / 最大并发 | 间隔 |
|---|---|---:|---:|
| ScholarOne | Selenium | 3 / 6 | 4 秒 |
| Editorial Manager | Playwright | 3 / 6 | 0 秒 |

管理员在「系统设置 → 浏览器引擎」保存全局默认和各投稿系统规则。普通用户可在「期刊配置」按刊覆盖，留空跟随默认。优先级：单刊 > 投稿系统 > 全局。环境变量 `MANUSCRIPT_DESK_BROWSER_ENGINE` 只提供未保存时的全局默认值，不会强制所有期刊使用同一引擎。只实现一种引擎的平台只能用该引擎。

普通用户在「期刊更新 → 并发设置」可在管理员上限内调整本账号的总并发和各平台并发。总并发是两个平台共享的名额，不是各平台分别拥有的名额。选择「跟随系统」或「恢复默认」可取消个人限制。偏好按账号保存，适用于手动更新、定时任务、快捷指令和失败重试；保存后尚未派发的期刊按新值排队，正在查询及其自动重试不中断。个人设置不更改平台的全局启动间隔。

管理员可在网页调整系统总并发（1–12，不超过部署限制）、各平台最大并发（1–6）、账号默认并发（不超过平台上限）和间隔（0–60 秒）。平台最大并发为 1 时，间隔从上一刊结束算起；大于 1 时，按启动时间错开。所有用户共享系统与平台名额。总并发选「自动」时按平台配置合计：默认 3+3，两个平台各选 6 后可至 12。仅选总并发 12 不会改变平台设置。

`MANUSCRIPT_DESK_MAX_BROWSER_WORKERS` 是混合引擎进程的硬上限，最大 12。新部署脚本设为 12；未设置时兼容旧环境，默认引擎为 Playwright 时为 6，Selenium 时为 2。Playwright 池最多 6 个独立上下文（2 × 3），空闲 120 秒释放。其余名额可供 Selenium 使用。全部期刊使用 Playwright 时不超过 6 刊。启动时锁定引擎，重试不切换引擎。建议按实际内存和临时空间做离线压测后再提高上限。

扩展平台：在 `provider_origins.py` 注册受信 HTTPS 域，在 `browser_engines.py` 的 `PROVIDERS` 注册已实现的适配器和默认规则。Selenium 适配器实现 `fetch` 和 `close`，Playwright 适配器在池的事件循环内异步 `fetch`。不得从网页配置可执行代码或跳过来源检查。上线前补充该平台的登录、解析、状态分类和异常测试。

如需开放 12 路混合并发，在部署目录的私有 `production.env` 中设置：

```text
MANUSCRIPT_DESK_BROWSER_ENGINE=playwright
MANUSCRIPT_DESK_MAX_BROWSER_WORKERS=12
```

等活动任务结束后，在部署目录运行 `docker compose up -d --no-deps manuscript-desk`，再到「期刊更新」核对并行上限。提高上限前请检查 CPU、内存、`/dev/shm`、`/tmp` 可用空间和投稿平台限制。不要通过增加 `WEB_CONCURRENCY` 提高查询并发。

若要统一使用某种引擎，请在网页设置各平台默认值，并核对单刊覆盖。只有修改部署环境变量才需要重建容器。

## Chromium 配置

标准 Docker 镜像包含系统 Chromium，Playwright 直接使用该可执行文件，不在运行时下载浏览器。Selenium 使用与 Chromium 匹配的 ChromeDriver。部署环境可显式设置：

```text
MANUSCRIPT_DESK_CHROMIUM=/usr/bin/chromium
MANUSCRIPT_DESK_CHROMEDRIVER=/usr/bin/chromedriver
HOME=/tmp/manuscript-desk-home
XDG_CONFIG_HOME=/tmp/manuscript-desk-config
XDG_CACHE_HOME=/tmp/manuscript-desk-cache
```

应用为每个浏览器实例使用临时目录并在退出时清理。Playwright 上下文隔离 Cookie 和站点存储，但不提供进程级隔离。不要为了修复浏览器启动而关闭只读根文件系统、启用 privileged 模式或增加宽泛的宿主机可写挂载。

## SMTP 配置

- 系统 SMTP 由管理员维护，用于账号邀请、验证码和恢复邮件，也可供用户选择用于自动化摘要邮件。
- 用户个人 SMTP 属于各自租户，只能由该用户查看和修改。
- SMTP 密码只写入 SecretStore，SQLite 仅保存秘密引用；页面和 API 不会回显明文密码。
- 普通用户只有在管理员对当前系统 SMTP 配置完成真实成功测试后，才能新选择系统发送通道。
- 修改系统 SMTP 配置会使之前的成功状态变为“需要重新测试”。
- 系统 SMTP 不可用时，自动化任务不会静默回退到个人 SMTP。

## 快捷指令基础网址

每位用户可以在快捷指令页面单独设置一个外部可访问的基础网址。它只用于生成快捷指令链接；服务器绝不能把它当作可信回调地址、Provider 目标、请求 origin、邀请邮件来源或其他服务端出站请求目标。

## 敏感信息边界

以下内容不得加入 Git，也不应粘贴到公开 Issue 或日志中：

- 生产数据库及 WAL/SHM 文件；
- SecretStore 文件与长期密钥；
- 真实 `production.env`；
- SMTP、期刊账号或其他明文凭据；
- 稿件数据、个人邮箱和内部域名；
- 未经检查的生产日志和备份 manifest。
