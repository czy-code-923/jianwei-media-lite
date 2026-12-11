# 见微 · 媒体管家 Lite

个人或几个人使用的独立中文媒体后台。统一管理 Emby、求片、资源检索、自动追新、115 / OpenList 多网盘、癫影、馒头 PT 和 RSS。无 Telegram、Bot、Mini App、商店、支付、积分、卡码或双后台同步依赖。

基于媒体管家 v0.17.52（`ceb636ad1516f785626deb3de9b37387080b274c`）抽取成熟的命名、合集、入库、元数据、字幕、多盘调度和安全清理代码。Lite 使用 AGPL-3.0-or-later，保留上游 LICENSE、NOTICE 和对应源代码。网页底部持续提供本仓库源码链接。

**本仓库从未部署到原生产 VPS，也不包含原账号、数据库、网盘授权或运维目录。**

## 版本与验收

当前源码版本 `0.1.0`。正式安装资产以 [Releases](https://github.com/czy-code-923/jianwei-media-lite/releases) 的固定镜像 ID、`release.json` 与 `SHA256SUMS` 为准。[自动检查](https://github.com/czy-code-923/jianwei-media-lite/actions)使用独立数据库和隔离容器。

[交付与验收边界](docs/验收与资源预算.md)区分自动化回归、隔离实测、供应商真实账号和目标硬件验收。没有新授权、真实新域名和客户端时，不能把测试夹具当作网盘转存、付费解锁、首帧或长期播放成功。

## 运行方式

必需服务是 **Lite 应用 + 低配额 PostgreSQL**。应用内仅一个持久化串行工作器；API、队列和媒体解析入口共用进程。没有 Redis、商业用户服务或另一个调度器。选择保留 PostgreSQL 的事务与原租约模型，避免把数百项既有事务逻辑仓促改写为 SQLite；不声称 PostgreSQL 比 SQLite 实测更省。

Emby 可使用本机可选组件或用户自行配置的现有独立服务。OpenList、qBittorrent、癫影浏览器采集器、Caddy TLS 都按功能选择。OpenList复用已发布的4.2.10-jw.1依赖修订镜像，按固定SHA256加载，并随本版附完整后端/前端对应源码；其剩余上游告警边界见vendor-patches目录，不宣称零漏洞。采集器服务只保留小型控制进程，Chromium 每次操作启动并在 finally 中关闭；没有浏览器池。

## 一次安装

适用 Linux amd64、Python 3.12+、Docker Engine / Compose v2、OpenSSL；启用自启动管理需 systemd。其它架构本版没有镜像验收。

1. 从同一个正式 Release 下载源码包、`release.json`、`SHA256SUMS`，以及 `image-lite-*`、`image-database-*`。需要本机 Emby 则另下 `image-emby-*`；其他组件各自下载 `image-openlist-*`、`image-downloader-*`、`image-collector-*`、`image-tls-*`。下载器对应 `pt`、OpenList 对应 `cloud`、癫影采集器对应 `dian`。
2. 在下载目录先执行 `sha256sum -c SHA256SUMS --ignore-missing`，再解压源码到单独目录。不要通过 curl 管道执行远程安装脚本。
3. 在解压出的源码目录执行，例如：

```sh
sudo sh install.sh --root /opt/jianwei-lite --assets /path/to/release-downloads --profiles emby,cloud,dian
```

已安装后切换可选组件可用 `manager.py components --root /opt/jianwei-lite --assets /path/to/release-downloads --profiles emby,cloud`；只加载当前版本选中的镜像并停止取消选择的本项目组件。

只使用外部 Emby、无需可选组件时传 `--profiles ''`。缺少所选组件离线镜像会停止安装；不会改用浮动远程镜像。安装器再次核验所用资产 SHA256，再将已核验归档导入后的本地不可变镜像 ID 写入实例配置。Docker旧镜像库与containerd镜像库可能显示不同ID，来源ID与本地ID的映射保存到runtime/image-resolution.json；不会退回在线拉取。正式安装不需要在线 pip、npm 或 apt。

默认总控为 `http://127.0.0.1:13200`。首次随机管理员密码在 `/opt/jianwei-lite/runtime/data/initial-admin.txt`（0600）；用户名 `admin`。通过 SSH 端口转发访问并立即更改密码。没有通用默认口令。

```sh
ssh -L 13200:127.0.0.1:13200 user@YOUR_NEW_SERVER
```

本机 Emby 初次向导仅在回环 `13296`，同样通过隧道完成。之后在 Lite 的 Emby 页填 `http://emby:8096` 及该新 Emby 的访问令牌，并勾选受信任内网。连接测试会实时读取服务。请给 Emby 家庭用户设置长密码，并应用关闭转码/remux策略。新增的 Lite 家庭 Emby 用户默认关闭这三项；硬件编码不开放。

可选下载器的回环端口为 `13201`，容器内地址为 `http://downloader:13201`；在 Lite 下载器页添加它并勾选受信任内网。用户名 `admin`，随机初始密码保存在 `runtime/downloader-password.txt`（0600）。WebUI 的 Host、CSRF 与本机登录检查保持开启，密码修改后需同步更新 Lite 中保存的连接。

## 首次配置顺序

- **Emby**：连通性、家庭播放账号和可见库权限。Lite 的求片账号与 Emby 的播放账号相互独立，不引入会员、续期或收费身份。
- **网盘连接**：托管 OpenList 或用户自管 OpenList 挂载。115 可用 App 扫码；其他驱动按其真实 Cookie、OAuth、扫码字段配置。旧缓存不能代替实时目录测试。
- **刮削资料源**：TMDB / TVDB 凭据及需要的辅助源。未知或有歧义的作品等待手工指定编号，不猜季数。
- **媒体库与目录**：分类绑定到 Emby 原生库的 `/media/jianwei/...` SSD 目录；可建立独占目录并绑定某网盘文件夹。不会直接把网盘当作 Emby 元数据目录，也不会更改原生库观看权限。
- **存储策略**：默认云端直存、本地单文件上限 4GiB、保底 5GiB、后台下载一个、保种与保留源各自开启。主盘、副盘及每份副本保存期在高级策略中独立配置。
- **PT / 癫影 / RSS**：馒头使用专用访问令牌；其它 PT 接 Torznab / RSS，Media Saber 不是依赖。癫影使用正常站方登录；付费解锁默认关闭，每日份数、积分、单份积分分别限制，中断意图先只读核对，不盲目再次付费。
- **自动化**：初始暂停。确认连接、账号和存储策略后再开启；默认一条持久工作链，低频增量、账号间隔、429退避和播放优先继续生效。人物图默认关闭。

家庭用户登录同一中文网页，只能提交、查看和取消自己的求片；管理员可查看全部并确认执行。相同作品合并任务，相同提交编号绑定原始内容；取消共享求片不取消其他家庭成员的任务。

## 新域名与公网

先把一个**新的域名**解析到新主机，并放行 TCP80/443，再下载同版本 TLS 镜像。在“域名与维护”配置域名和证书邮箱。Caddy 自动申请和续期，状态页显示已有证书到期时间；签发前不会通过 HTTP 开放管理页面。可关闭入口或删除证书；应用端口仍是回环监听。不要填入原生产域名。

管理员会话、CSRF、登录限流、密码恢复、动态验证码、加密凭据和账号状态检查独立运行。开启域名需安装并运行本机控制服务；容器不挂 Docker socket。

支持 302 的 Emby 客户端可以尝试 `https://YOUR_NEW_DOMAIN/emby` 入口。每次媒体请求使用客户端自己的 Emby 令牌核对用户、媒体库可见性、资源 ID 和版本归属，再选择健康等价副本；禁止未知媒体字节通过普通 API 代理。原生 Emby 网页与全部第三方客户端的兼容性没有统一验收。不要把管理后台账号当作 Emby 播放账号。

默认不把视频代理到 VPS。本地视频通过公网入口播放也必须在“播放调度 → 代理与本地传输”显式开启，受同一全局并发和限速预算约束。非裸302来源必须明确开启代理，才会受并发和每连接限速约束；网盘登录成功不等于支持直接播放。原生 Emby 内部 STRM 使用受控签名引用，只能供 Emby 内部探测，公网 Caddy 屏蔽该路径。生产客户端起播与长期观看需要用户以后另测。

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

2核2G / 30G 是设计目标，**不是已经通过的真实整机承诺**。每个组件的上限相加不能当作真实占用。低配应优先云端转存；PT大文件不能先塞进30G主机。后台会做大小预检和空间预留；空间不足时等待，保留进度和明确原因。

应用元数据（不含视频）默认预算1536MiB、可再生图片缓存128MiB、审计30天、已投递本地事件7天；Docker日志每服务最多2×3MiB；只保留一份备份。Emby自己的元数据与缓存、OS、镜像及回滚镜像均须计入磁盘和内存，不被这些应用预算覆盖。低配全组件同时峰值、真实媒体下载、全部网盘和客户端播放仍需实测。

保留的剧集封面降级逻辑使用 FFmpeg 只解码一张静态图，子进程单线程、128MiB数据限制、20秒CPU限制；不会因此启用服务器视频转码或remux。正式镜像包含该解码工具，大小计入镜像预算。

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
