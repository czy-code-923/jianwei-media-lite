# 见微 · 媒体管家 Lite

个人或几个人使用的独立中文媒体后台。统一管理 Emby、求片、资源检索、自动追新、115 / OpenList 多网盘、癫影、馒头 PT 和 RSS。无 Telegram、Bot、Mini App、商店、支付、积分、卡码或双后台同步依赖。

基于媒体管家 v0.17.52（`ceb636ad1516f785626deb3de9b37387080b274c`）抽取成熟的命名、合集、入库、元数据、字幕、多盘调度和安全清理代码。Lite 使用 AGPL-3.0-or-later，保留上游 LICENSE、NOTICE 和对应源代码。网页底部持续提供本仓库源码链接。

**本仓库从未部署到原生产 VPS，也不包含原账号、数据库、网盘授权或运维目录。**

## 版本与验收

当前源码版本 `0.1.35`。正式安装资产以 [Releases](https://github.com/czy-code-923/jianwei-media-lite/releases) 的固定镜像 ID、`release.json` 与 `SHA256SUMS` 为准。[自动检查](https://github.com/czy-code-923/jianwei-media-lite/actions)使用独立数据库和隔离容器。

[交付与验收边界](docs/验收与资源预算.md)区分自动化回归、隔离实测、供应商真实账号和目标硬件验收。没有新授权、真实新域名和客户端时，不能把测试夹具当作网盘转存、付费解锁、首帧或长期播放成功。

## 运行方式

必需服务是 **Lite 应用 + 低配额 PostgreSQL**。应用内仅一个持久化串行工作器；API、队列和媒体解析入口共用进程。没有 Redis、商业用户服务或另一个调度器。选择保留 PostgreSQL 的事务与原租约模型，避免把数百项既有事务逻辑仓促改写为 SQLite；不声称 PostgreSQL 比 SQLite 实测更省。

Emby 可使用本机可选组件或用户自行配置的现有独立服务。OpenList、qBittorrent、癫影浏览器采集器、Caddy TLS 都按功能选择。OpenList复用已发布的4.2.10-jw.1依赖修订镜像，按固定SHA256加载，并随本版附完整后端/前端对应源码；其剩余上游告警边界见vendor-patches目录，不宣称零漏洞。采集器服务只保留小型控制进程，Chromium 每次操作启动并在 finally 中关闭；没有浏览器池。

## 一次安装

适用 Linux amd64、Python 3.12+、Docker Engine / Compose v2、OpenSSL。共享资源配额及自启动管理需要 systemd + cgroup v2；其它架构本版没有镜像验收。`--no-systemd` 仅供自行管理进程的高级部署，不具备这里的整组配额保证。

1. 从同一个正式 Release 下载源码包、`release.json`、`SHA256SUMS`，以及 `image-lite-*`、`image-database-*`。Emby为独立许可，不在Release中重新分发二进制；其他组件各自下载 `image-openlist-*`、`image-downloader-*`、`image-collector-*`、`image-tls-*`。下载器对应 `pt`、OpenList 对应 `cloud`、癫影采集器对应 `dian`。
2. 在下载目录先执行 `sha256sum -c SHA256SUMS --ignore-missing`，再解压源码到单独目录。不要通过 curl 管道执行远程安装脚本。

启用本机 Emby 前，本人需从官方源取得本版清单固定的镜像。先核验并解压Lite源码，再执行：

```sh
sudo python3 scripts/manager.py fetch-emby --assets /path/to/release-downloads
```

该命令只拉取`release.json`指定的官方不可变摘要，并校验平台、所有文件系统层和运行配置。目标主机离线时，可在本人联网Linux机器加`--export-emby /path/emby-personal.tar.gz`导出个人安装包及`.sha256`，在目标机先`sha256sum -c emby-personal.tar.gz.sha256`、再`docker load -i emby-personal.tar.gz`，最后执行安装。安装器会再次核对本地镜像，不凭版本标签冒充相同内容，也不会自动在线回退。此获取流程依据[Emby官方条款](https://emby.media/terms.html)，不改变Emby本身的使用许可。

在解压出的源码目录执行安装，例如：

```sh
sudo sh install.sh --root /opt/jianwei-lite --assets /path/to/release-downloads --profiles emby,cloud,pt,dian --resource-memory-mib 1536 --resource-cpus 1
```

已安装后切换可选组件可用 `manager.py components --root /opt/jianwei-lite --assets /path/to/release-downloads --profiles emby,cloud`；只加载当前版本选中的镜像并停止取消选择的本项目组件。

新安装同时选择本机Emby和采集器时，默认服务组预算1536MiB/1CPU；其它新安装默认1024MiB/1CPU。显式参数和已保存的配额优先。已有1024MiB实例要加入完整采集功能时，先用下文`resources`命令调整预算，再启用组件；程序不会偷偷提高用户已设的限额。

管理员可在 **域名与维护 → 癫影浏览器** 开启或关闭采集器。这项开关只操作采集容器，保存后重启仍生效。关闭会停止接收新的癫影操作，正在处理的操作有时间正常收尾。站点凭据、待办任务和现有已入库媒体继续保留。没有计划使用癫影时，安装命令可省略 `dian`，也可省略采集镜像。若希望以后直接网页开启，在安装或升级资产目录保留同版本的 `image-collector-*`，安装器会先校验并导入，省略 `dian` 时暂不启动它。若当初未导入，可用上文 `components` 命令加上 `dian` 和当前已启用的组件，将同版本镜像导入并启动。

只使用外部 Emby、无需可选组件时传 `--profiles ''`。缺少所选开源组件离线镜像或本人取得的匹配Emby镜像会停止安装；不会改用浮动远程镜像。安装器再次核验所用资产 SHA256，再将已核验归档导入后的本地不可变镜像 ID 写入实例配置。Docker旧镜像库与containerd镜像库可能显示不同ID，来源ID与本地ID的映射保存到runtime/image-resolution.json；不会退回在线拉取。正式安装不需要在线 pip、npm 或 apt。

默认总控为 `http://127.0.0.1:13200`。首次随机管理员密码在 `/opt/jianwei-lite/runtime/data/initial-admin.txt`（0600）；用户名 `admin`。通过 SSH 端口转发访问并立即更改密码。没有通用默认口令。

主管理员可在「账号安全 → Emby 密码同步」选用与原生 `rn-media-admin` 共用密码，默认关闭。开启时验证当前密码一致，之后在 Lite 修改密码会先核验 Emby 登录，再更新 Lite。本功能只变更这一个原生管理员，保留家庭账号和播放会话。该原生管理员正在播放时，改密会等待用户停止播放后再由用户提交。如果同步中断，请用同一个新密码重试。使用恢复码重置 Lite 密码后，同步关闭，可在两边当前密码一致时重新启用。

```sh
ssh -L 13200:127.0.0.1:13200 user@YOUR_NEW_SERVER
```

本机 Emby 初次向导仅在回环 `13296`，同样通过隧道完成。之后在 Lite 的 Emby 页填 `http://emby:8096` 及该新 Emby 的访问令牌，并勾选受信任内网。连接测试会实时读取服务。请给 Emby 家庭用户设置长密码，并应用关闭转码/remux策略。新增的 Lite 家庭 Emby 用户默认关闭这三项；硬件编码不开放。

可选下载器的回环端口为 `13201`，容器内地址为 `http://downloader:13201`；在 Lite 下载器页添加它并勾选受信任内网。用户名 `admin`，随机初始密码保存在 `runtime/downloader-password.txt`（0600）。WebUI 的 Host、CSRF 与本机登录检查保持开启，密码修改后需同步更新 Lite 中保存的连接。

## 首次配置顺序

- **Emby**：连通性、共享家庭账号和媒体库权限。同一组 Emby 家庭账号凭据可登录 Lite 求片及 Emby 播放。
- **网盘连接**：托管 OpenList 或用户自管 OpenList 挂载。115 可用 App 扫码；其他驱动按其真实 Cookie、OAuth、扫码字段配置。旧缓存不能代替实时目录测试。
- **刮削资料源**：TMDB / TVDB 凭据及需要的辅助源。未知或有歧义的作品等待手工指定编号，不猜季数。
- **媒体库与目录**：分类绑定到 Emby 原生库的 `/media/jianwei/...` SSD 目录；可建立独占目录并绑定某网盘文件夹。不会直接把网盘当作 Emby 元数据目录，也不会更改原生库观看权限。

内置分类优先使用见微媒体管家的精选拼贴封面，图源来自 TMDB。播放器的图片组件若没有附带登录头，公共分类可读取固定封面，作品、季和单集图片使用从已授权列表取得的限时图片标记。媒体列表与播放继续检查会话和库权限。
- **存储策略**：默认云端直存、本地单文件上限 4GiB、保底 5GiB、后台下载一个、保种与保留源各自开启。主盘、副盘及每份副本保存期在高级策略中独立配置。
- **PT / 癫影 / RSS**：馒头使用专用访问令牌；其它 PT 接 Torznab / RSS，Media Saber 不是依赖。癫影使用正常站方登录；付费解锁默认关闭，每日份数、积分、单份积分分别限制，中断意图先只读核对，不盲目再次付费。
- **自动化**：初始暂停。确认连接、账号和存储策略后再开启；默认一条持久工作链，低频增量、账号间隔、429退避和播放优先继续生效。人物图默认关闭。

家庭用户登录同一中文网页，只能提交、查看和取消自己的求片；管理员可查看全部并确认执行。相同作品合并任务，相同提交编号绑定原始内容；取消共享求片不取消其他家庭成员的任务。

在「家庭账号」可创建、启停、重设和删除共享家庭账号，并编辑账号名及媒体库权限。重设时可勾选加密保存，管理员再次验证身份后可查看 Lite 保存的最后一个密码。已有 Emby 密码无法从哈希还原。在 Emby 原生界面改过密码后，Lite 保存的副本需通过重新设置更新。播放账号的同播设备上限填 0 表示不限。各线路共享该额度，客户端播放进度通知可续租，停止或退出会释放额度。

Emby 原生管理员的名称和密码在 Emby 管理台的「设置 → 用户」中修改。通过本机 `13296` 的 SSH 隧道访问管理台，使用你为原生管理员设置的密码。Lite 的 Emby 连接使用单独的 API 密钥。

在「媒体库与目录」可一键创建电影、剧集、动画、纪录片、综艺和音乐基础库，也可使用「新建媒体库」建立独立库。再通过「分类绑定」设置后续入库目标，或通过「专属目录规则」绑定指定网盘目录。调整绑定只影响后续整理。「资源与映射」支持批量识别、手工指定资料、正式入库、同一网盘内移动源文件、修复已移动的路径和按完整文件名确认删除。移动前确认目标空闲，移动后核对源和目标，再更新映射并保留原 Emby 版本身份。切换「刮削资料源」里的封面、人物头像或丰富资料只影响后续写入，Emby 识别依赖的 NFO 标题、作品编号与季集继续保留。

## 新域名与公网

把管理域名和独立的播放域名解析到 Lite 主机。独占 TCP 80/443 的主机可以安装同版本 TLS 镜像，在「域名与维护」选择 Lite 管理证书并填写证书邮箱。Caddy 自动申请和续期，状态页显示证书到期时间和公网连通性。关闭入口或删除证书后，回环管理端口继续可用。

管理员会话、CSRF、登录限流、密码恢复、动态验证码、加密凭据和账号状态检查独立运行。开启域名需安装并运行本机控制服务；容器不挂 Docker socket。

已有反向代理的主机可在「域名与维护」选择外部反向代理。为管理和播放分别新增独立站点，上游均为 `127.0.0.1:13200`。代理覆盖 `X-Forwarded-Proto` 和 `X-Forwarded-For`，透传 `Host`。管理站点屏蔽 `/emby/` 与 `/media/`，播放站点仅转发 `/emby/*` 和 `/health`。签发、续期和更换域名由外部代理管理，修改域名时同步更新 DNS 和代理站点。

装有 Certbot 和官方 `certbot-dns-cloudflare` 插件的外部反代主机可在同一页面打开「Cloudflare DNS 验证」。使用仅授权目标区域、具备 DNS 编辑权限的 API Token 先测试签发，再申请或保存续期设置。测试使用 ACME 的测试环境。首次签发需联系邮箱，外部反代需加载签发后的证书。已有证书只允许修改本实例的专用 Certbot 证书并核对域名完全一致。令牌保存在主机权限为 `0600` 的文件内，网页只显示配置状态。

在支持 302 的 Emby 客户端中填写 `https://YOUR_PLAYBACK_DOMAIN/emby`，用 Emby 用户登录。此前直接连接原生 Emby 的客户端需通过播放域名重新登录。Lite 从 Emby 登录响应绑定账号，仅保留令牌摘要，绑定有效期 90 天。媒体请求向 Emby 校验令牌、媒体库可见性、资源 ID 和版本归属，再选择健康副本。播放器与网页的支持范围取决于客户端。

在「网盘连接 → 播放方式」为每块网盘设为仅 302、仅代理或双持，双持默认先直连。在「播放调度 → 独立播放线路」添加带名称的入口，分别指定直连、代理或自动选择，并可限定到一块网盘。打开 Emby 客户端，把对应的 `https://YOUR_PLAYBACK_DOMAIN/emby/line/线路标识` 填为服务器地址。所有线路仍受网盘实测能力、资源授权和全局传输限制约束。

在「播放调度 → 起播与默认线路」可以开启四川本地取链。四川节点在与播放器共用公网 IPv4 的电脑上运行 `python scripts/sichuan-signing-proxy.py`，默认绑定 `127.0.0.1:17843`。通过已有的专用私网或 SSH 隧道向 Lite 容器提供该端口，再在后台填写 Lite 可访问的私网 HTTP 地址与共享的四川公网 IPv4。直连私网时，用 `--listen` 指定隧道网卡地址，并用 `--peer` 限定 Lite 端地址。Windows 可以加 `--source-address`、`--interface-index` 和 `--resolver`，让节点使用指定的实体网卡和 DNS。该节点只处理 115 HTTPS 签发和单字节校验，115 登录凭据仍由 Lite 通过端到端 HTTPS 发送给 115。

只有启用了「选中省份仅 302」的地区规则、当前地址属于四川且与配置的公网 IPv4 一致，才会尝试本地取链。节点断开或超时会短暂退避并由 Lite 服务器继续签发 302。代理线路、IPv6、不同公网出口和未命中规则时沿用服务器取链。

播放器分开填写主机、端口和路径时，使用播放域名、HTTPS `443` 和 `/emby/line/线路标识`。Lite 兼容追加原生 `/emby` 前缀的播放器，登录前允许服务探测，媒体库与播放继续使用用户授权。

客户端可只填写主播放域名。默认入口优先 302，允许启用的代理兜底。可在「播放调度 → 起播与默认线路」将主域名绑定到指定线路。显式填写的线路路径使用自己的设置。外部反代应仅在播放虚拟主机将裸路径的 Emby API 映射到 `/emby/`，托管反代会自动生成配置。

「播放调度 → 配置播放域名」可登记多个域名，并为每个域名单独绑定线路。在「独立播放线路」中，每个域名都有单独的无后缀入口，可编辑取源和地区规则。无后缀规则仅影响该域名的默认地址，带后缀的地址仍按其各自线路配置执行。同一 Cloudflare 区域可同时使用橙云和仅 DNS 两类记录。选择仅 DNS 时，播放客户端直达反代，域名须具备公开信任的源站证书。「验证 HTTPS」会检查 Emby 公开接口、证书到期和 Cloudflare 接入状态。代理视频由选定线路传输，直链视频由网盘直接发送给客户端。

「地区分流」支持多选大陆省份。每条自动线路可继承全局名单或独立选择。所选省份默认优先 302，也可设置仅用 302。名单清空、未入选省份、境外和未识别 IP 走代理。全局地区规则可用于默认入口。离线 IPv4 和 IPv6 表使用内存映射，默认每 30 天检查官方上游，校验 Git 对象并验证两张新表后一起切换，失败时继续使用旧表。后台显示数据日期和更新状态，也可手动发起检查。对于 Cloudflare 橙云，反代理应仅信任官方代理网段的客户端 IP 标头，并覆盖送给 Lite 的 `X-Forwarded-For`。

「服务器媒体传输」可设置 1–64 路全局连接。每个网盘可单独设置 1–64 路代理连接，填 0 沿用该盘播放会话上限。多个播放器、临时探测和原文件读取仍受有效配额和鉴权约束。每路速率取全局与网盘上限的较低值，已连接的代理流在下一次租约检查时采用新速率。并发降低后在途流量可继续，新连接采用新上限。

「起播与缓存」可配置链接预热和每盘已验证取源引用的有效期。通过代理读取的小型已核实首尾字节范围可在 Lite 的有界内存缓存中复用。视频、鉴权接口及 302 地址在 Cloudflare 侧使用缓存旁路，保留客户端原始 Range 行为。可在后台使用该区域 Cache Rules 编辑令牌检查和设置单一播放域名的旁路，也可在 Cloudflare 网页手动配置匹配播放域名的规则。

115 稳定编号的文件身份证明会在近期观看后安排后台续验。空闲时每次处理一条，仍遵守网盘请求间隔。链接预热使用同一设备在当前域名和线路上已经验证的播放器请求特征。网盘有其他播放或正在排队签发时，浏览详情不会争用取链额度。实际 302 地址仍按当前地址和播放器签发，并经过匿名 Range 与文件大小校验。

默认不把视频代理到 VPS。本地视频通过公网入口播放也必须在“播放调度 → 代理与本地传输”显式开启，受同一全局并发和限速预算约束。非裸302来源必须明确开启代理，才会受并发和每连接限速约束；网盘登录成功不等于支持直接播放。原生 Emby 内部 STRM 使用受控签名引用，只能供 Emby 内部探测，公网 Caddy 屏蔽该路径。生产客户端起播与长期观看需要用户以后另测。

资源检索和求片的剧集季数可以留空（全部季）、填单季或填写闭区间（例如 `1-3`）。填写单集或合集集数时先选定一季。跨季检索按季分页，并显示候选所属季。启用癫影浏览器时每页检索一季，减少网页排队时间。求片用资料源核对已播季集，再按缺集生成去重任务。

## 升级、备份、恢复和卸载

所有命令只操作独立 `jianwei-lite` Compose 项目及指定安装目录，不执行生产 SSH，不执行 Docker 全局 prune。

```sh
# 同一版本离线资产先完整下载并校验
sudo python3 /opt/jianwei-lite/current/scripts/manager.py upgrade --root /opt/jianwei-lite --assets /path/to/new-release
sudo python3 /opt/jianwei-lite/current/scripts/manager.py backup --root /opt/jianwei-lite
sudo python3 /opt/jianwei-lite/current/scripts/manager.py restore --root /opt/jianwei-lite
sudo python3 /opt/jianwei-lite/current/scripts/manager.py rollback --root /opt/jianwei-lite
sudo sh /opt/jianwei-lite/current/uninstall.sh --root /opt/jianwei-lite
```

升级先核验源码及镜像，再备份、切换版本并检查健康接口的**实际版本号**；失败恢复旧源码、镜像配置和数据库。正常保留上一版本以便手动回滚。卸载只停止本项目，保留 runtime 数据；重新启动当前 Compose 即可恢复。自启动由 Docker restart policy 和本项目 systemd 服务共同管理。

升级沿用实例中已经开启的组件和浏览器开关。先备齐这些组件的新版本离线镜像；任一缺失都会在停止现有服务之前报错。组件开关通过网页的浏览器控制或本机 `components` 命令单独修改。

恢复前会核对已认证备份的版本与目标源码；不匹配时在停止服务之前拒绝操作。只保留一份备份意味着后续手工备份或下一次升级会替换早期快照；若上一版已没有匹配快照，手动回滚会明确拒绝，不能把新数据库强行交给旧代码。

备份只保留一份 `runtime/backups/latest.jwbackup`，AES-256-CBC 加密并用独立派生密钥做 encrypt-then-HMAC；认证通过后才解密。`runtime/backup.key` **不在备份内**，必须另行安全保存。备份包含数据库、加密授权、master.key、SSD元数据、STRM及Emby必要配置，排除下载视频、暂存、日志和再生缓存。创建备份和恢复时暂时停止本项目相关应用以保持一致性，不意味着视频内容已备份。

管理员忘记密码：

```sh
sudo python3 /opt/jianwei-lite/current/scripts/manager.py reset-admin --root /opt/jianwei-lite
```

新的随机密码写入 `runtime/admin-reset.txt`，撤销原会话和原管理员TOTP。家庭求片账号可用本人保存的一次性恢复码恢复；恢复后旧码失效并显示新码。

## 迁移

这是新系统，不直接挂载旧数据库，不导入商业身份和生产凭据。见 [迁移说明](docs/迁移说明.md)。安装前最好先用新的 Emby / 空网盘测试目录做小样本；全部供应商凭据都需用户自行重新授权。

## 资源与边界

完整组件推荐服务组预算 **1核 / 1536MiB**，并为OS、Docker和已有服务另留空间。1024MiB配额已实测能冷启动7服务和传输64MiB，但浏览器因预算不足持续延后，不能称为全功能通过。暖构建机曾在1GiB cgroup中完成全部操作，进程PSS却超过1GiB；冷启动整机结果揭示了共享代码页的记账差异，不能只取较好的一轮数字。正式Release的`whole-host-verification.json`分别记录1/1.5/2GiB整机和不同服务配额，只有`passed: true`的档位通过该合成负载。

独立systemd slice限制本项目总量、禁止该组使用交换空间，并按主机可用内存与CPU负载延后后台任务。每个组件的上限相加不能当作实际占用。低配应优先云端转存；PT大文件不能先塞进30G主机。后台会做大小预检和空间预留；空间不足时等待，保留进度和明确原因。

后台总览会显示整组实际占用与上限。浏览器和封面解码跨进程共用一个重型任务名额；监测失联或余量不足时保留任务并重试。下载器默认一个下载、两个上传、两条磁盘IO线程与80个连接，可在原生下载器自行调整。预算可独立修改，例如：

```sh
sudo python3 /opt/jianwei-lite/current/scripts/manager.py resources --root /opt/jianwei-lite --resource-memory-mib 1536 --resource-cpus 1
```

降低限额前会检查现有工作集；不满足安全余量时拒绝降低。这个限额只作用于Lite，不会调整其它项目。你的2核2G主机还需给系统、Docker和已有服务保留空间；不把未测量的其它服务视为零开销。

应用元数据（不含视频）默认预算1536MiB、可再生图片缓存128MiB、审计30天、已投递本地事件7天；Docker日志每服务最多2×3MiB；只保留一份备份。Emby自己的元数据与缓存、OS、镜像及回滚镜像均须计入磁盘和内存，不被这些应用预算覆盖。低配全组件同时峰值、真实媒体下载、全部网盘和客户端播放仍以验收报告的实际覆盖为准。

页面布局参考 [Tabler](https://github.com/tabler/tabler) 的分组导航、表单和表格，以及 [shadcn/ui Dashboard](https://github.com/shadcn-ui/ui/blob/main/apps/v4/app/%28app%29/examples/dashboard/page.tsx) 的响应式工作区。前端使用本地 CSS 和 JavaScript，离线安装无需 UI 框架或 CDN。

保留的剧集封面降级逻辑使用 FFmpeg 只解码一张静态图，子进程单线程、192MiB数据限制、2MiB线程栈限制、20秒CPU限制；不会因此启用服务器视频转码或remux。正式镜像包含该解码工具，大小计入镜像预算。

## 开发检查

```sh
python -m pip install '.[test]'
# 只允许独立可丢弃数据库
export JW_DATABASE_URL=postgresql://test:password@127.0.0.1:5432/test
export JW_TEST_MODE=disposable
export JW_LITE_WORKER=0
python -m pytest -q tests
node --check orchestrator/static/lite.js
```

Python依赖使用带SHA256的锁文件，网页资产全部离线。正式Release包含固定镜像和上游可选开源组件的对应源码包。直接从源码构建的默认基础镜像标签会由构建器解析为摘要并记入正式清单；部署时使用镜像ID，不依赖 latest。
