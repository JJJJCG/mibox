# mibox

在网页上手动选歌，可以用浏览器、小爱音箱或两端一起播放。支持 DLNA 投放、经典 AirPlay 音频接收，以及可选的 AI 问答与 Home Assistant 播报。

小爱音箱通过 `miservice` 接收音频地址，再从 MiBox 拉取音频。每台音箱维护一份队列，浏览器独播按标签页隔离。升级时保留原有 `conf/` 和 `music/` 挂载，已有歌单与设备配置可以继续使用。AirPlay 默认关闭。

界面分两个页面：

| 页面 | 路径 | 内容 |
|---|---|---|
| 播放端 | `/` | 左栏为播放控制与队列，右栏为音乐库。窄屏自动上下排列 |
| 后台 | `/admin` | 设备、配置、AI 桥接（需要口令） |

## 后台（/admin）

设备接入、全部配置项、AI 桥接设置都收在后台页里，`/` 只留日常要用的播放与音乐库。

进入后台需要输入口令，默认 **`123456`**，改的话直接改 `core/const.py` 里的
`ADMIN_PASSWORD`。

> ⚠️ **这只是一个形式，不是真实的访问控制。** 口令明文写在代码里，登录成功后
> 只种一个固定值的 cookie（`mibox_admin=ok`），而且**底下那些配置接口本身没有
> 任何鉴权**——不登录直接调 `/api/config` 一样能改配置。它是为了「日常用的界面
> 干净一点、别误触」而做的门面，别把它当安全边界。真要暴露到公网请自己在前面
> 加一层反代鉴权。

## 部署

GitHub Actions 仅构建 `linux/amd64`。推送到 `main` 会在测试通过后发布 `ghcr.io/jjjjcg/mibox:latest`。在 Actions 的 **build → Run workflow** 选择功能分支，可以发布对应的测试标签。分支名中的斜杠会替换成短横线，例如 `feature-manual-music-airplay`。

1. 下载同一分支的 `docker-compose.yml`，将 `MIBOX_HOSTNAME` 改为宿主机局域网 IP。使用此功能分支时，先在同一终端运行 `export MIBOX_TAG=feature-manual-music-airplay`，也可将 `MIBOX_TAG=feature-manual-music-airplay` 写入 Compose 的 `.env` 文件。
2. 在 Compose 目录执行以下命令。已有用户保留原来的配置与音乐目录。

```bash
mkdir -p conf music
docker compose pull
docker compose up -d
```

3. 打开 `http://宿主机IP:8080`。本机独播无需登录。使用音箱时，进入「后台 → 配置」用米家 App 扫码登录，也可手动填写账号密码或 Cookie。
4. 在「设备」勾选要接入的音箱并保存。回到播放页选择输出，再到音乐库手动点播。

## 端口

| 端口 | 协议 | 用途 |
|---|---|---|
| 8080 | TCP | Web 界面、REST API、音乐文件、转码缓存 |
| 8200 | TCP | DLNA 设备描述 / SOAP 控制 |
| 1900 | UDP | SSDP 组播发现 |
| 5000 | TCP | AirPlay 控制，可改 |
| 5353 | UDP | mDNS 设备发现 |
| 6001–6010 | UDP | AirPlay 音频、控制和时钟 |

## 注意事项

通过 DLNA 投放普通 MP4 时，若第一条音轨是支持的 AAC-LC 且源站支持 HTTP Range，
服务会读取 MP4 索引并预取前两秒音频，随后通过同一个局域网地址持续提供 ADTS（.aac）。
音箱可按字节读取或拖动进度，源视频按需分块获取。日志中会显示「AAC 索引就绪」。
其它视频（含分片 MP4）或不支持 Range 的源站使用完整缓冲，再由 FFmpeg
原样复制第一条音轨。两条路径在播放和跳转时都保留原始编码。AAC 输出为 ADTS（.aac），
MP3、FLAC 保持原格式，Opus/Vorbis 使用 Ogg，ALAC 使用 M4A，常见整数 PCM 使用 WAV。
音箱需支持相应的编码和封装。完整缓冲的输入文件上限为 200 MiB。
Play 请求会立即确认，准备期间状态为 `TRANSITIONING`。若视频没有音轨、编码未列入支持范围或提取失败，
控制端可通过 GetTransportInfo 读到 `STOPPED` 和 `ERROR_OCCURRED`。

1. **必须 host 网络**。SSDP 要绑 UDP 1900 收组播，bridge 模式下 DLNA 发现会完全失效。
2. **`MIBOX_HOSTNAME` 必须正确**。音箱是自己去拉 URL 的，这个地址写错就会播不出声。
3. **FLAC 保持无损**。音乐库直接播放 FLAC 原文件，DLNA 跳转进度时也只复制音轨。即使音箱启用了强制转码，FLAC 也不会转为 MP3。不支持 FLAC 的音箱可能无法播放。
4. **投递模式**按型号自动选择（`play_by_url` 或 `play_by_music_url`），可在配置里逐台覆盖。
5. **优先用扫码登录**。它走米家（`sid=mijia`）拿到 `userId` + `passToken`，自动填入 Cookie，
   再用 passToken 换取 `micoapi` 凭据——与 xiaomusic 的链路一致，可绕开账号密码常见的短信验证。
   账号密码与手动粘贴 cookie 仍然保留作为兜底。

## 选择播放设备

- **本机播放**默认从当前标签页出声。浏览器在播放结束时上报 `ended`，服务端据此切歌。每个会话通过 `X-Mibox-Session` 区分，最多保存 16 个，闲置 6 小时后清理。
- **浏览器格式兼容**适用于本机独播和双端播放。FLAC 只播放原文件。浏览器无法解码时，本机提示并停止播放该曲，不自动切歌，也不干预音箱。其他格式仍可在解码失败时尝试一次 MP3 兼容副本。
- **音箱**只操作选中的小爱音箱。未连接音箱时仍可本机独播。
- **本机 + 音箱**让当前浏览器跟随所选音箱的音乐库队列。两端共享播放模式与曲序。暂停、继续、停止、切歌都以音箱状态为准。只有音箱队列负责切歌，浏览器不会重复推进。退出双端模式时，音箱可继续播放。DLNA 和 AirPlay 投放仅在音箱播放。
- **音箱音量**仅在选中音箱或双端播放时显示。本机音量由系统或浏览器控制。每台音箱在服务启动后第一次点播音乐库歌曲时应用默认音量 20，提前调过音量则沿用手动值。切歌不会重置音量。升级时，旧配置中的 38 视为原内置默认值，其他自定义值保留。
- **双端起播**每次点歌、切歌或单曲循环都使用独立的音箱地址。浏览器预加载音频，按服务器首次向音箱发送有效音频数据的时间对齐一次。投递成功后等满 3 秒仍未检测到取流就按投递时间起算。播放中只刷新曲目和控制状态，不再检查进度差或自动跳转。取流后音箱还需缓冲和解码，实际出声可能更晚。
- **本机时间偏移**按 0.05 秒调整，范围为 −2.00 至 +2.00 秒。可拖动或归零，旧设置超出范围时自动调整到最近的边界。本机先响就按「延后」，音箱先响就按「提前」。偏移按输出保存在此浏览器，每首歌起播时自动应用。负值在曲首等待，正值从稍后的位置播放。较大偏移可能截去曲首或曲尾。
- 如果浏览器拦截自动播放，点「点击开始播放」。浏览器使用独立的同源 `/browser/music/` 和 `/browser/cache/` 地址，支持按范围读取。APE、WMA 等不支持的格式会尝试转为 MP3。

## AirPlay 音频接收

使用 [Shairport Sync](https://github.com/mikebrady/shairport-sync/tree/4.3.7) 接收经典 AirPlay 音频。参考 [MiAir 的投递方式](https://github.com/KiriChen-Wind/MiAir/blob/main/miair/speaker.py) 和 [miair-next 的分型号策略](https://github.com/deerwan/miair-next/commit/cbb61d18792f8b0fe32d9cfa7f4688a34e131fec)，直播按普通音频投递。自动模式下 OH2、OH2P 等使用 44.1 kHz 双声道 WAV。X08C 等触屏型号、L05B、L05C、LX06、L16A 及启用强制转码的音箱使用 128 kbps MP3。后台可以手动指定格式。

接收器保留投送端音量和静音控制，采用 30 dB 的软件音量范围。首次检测到声音后先缓冲约 0.25 秒，再按采样速率发送。每次重连都会生成新的 WAV 文件头或从完整的 MP3 帧开始。AirPlay 的编码选项不影响曲库 FLAC。

1. 在「后台 → 配置 → AirPlay 音频接收」启用接收器，填写名称，指定一台已启用音箱。默认选择第一台，指定的设备离线时不会改投其他设备。
2. 保存并应用重启。确认后台显示「等待投送」。iPhone、iPad 或 Mac 与主机需在同一局域网，网络需允许 mDNS 组播。接收器没有配对口令，请只在可信网络使用。
3. 从苹果设备的音频输出列表选择上述名称。直播由输入源管理，音箱上报空闲不会关闭地址。输入连续中断 12 秒后回收会话。网页停止或手动点歌会立即关闭地址，原投放连续传输时不会抢回音箱。此时要再次投放，请先断开约 3 秒再连接。
4. 无声时先看后台的输入峰值。如果播放音乐时持续显示「未检测到有效声音」，检查投送端音量、静音和播放状态。已有峰值但连接数持续为零时，检查音箱能否访问 `MIBOX_HOSTNAME` 和 Web 端口。
5. 如果有输入峰值且发送量持续增长，先确认音箱音量。仍无声时，在后台勾选「AirPlay 直接投递 URL」并保存重启，保持原格式重试。直投使用 `player_play_url`，只影响 AirPlay。部分固件对实时流的兼容性不同，可再单独尝试切换格式。日志中的音频时长表示服务端写出量，不能确认音箱已解码或出声。

仅支持经典 AirPlay 音频。视频镜像、AirPlay 2 多房间和无延迟同步均不在支持范围内。接收与音箱缓冲会叠加延时，适合听音乐。

## 音乐库

「所有歌曲」支持按歌名或歌手搜索。回车或点击「搜索」只显示结果，点击某首的「播放」才会替换当前队列。「清除」恢复全部歌曲。文件夹、歌手、歌单都可展开和收起，点击组上的「播放」会播放整组。

- **歌手**取自音频标签（ID3 / MP4 / Vorbis / APEv2 / ASF 的键名都做了兼容）。
  没有标签时按文件名里的"歌手 - 歌名"猜一把，猜不出就算「未知歌手」。
  扫描时会顺手把歌手缓存进 `conf/library.json`，升级后第一次启动会补读一遍标签。
- **文件夹**支持层级，选择父目录会连同子目录一起播放。
- **歌单**可新建、删除、添加或移出歌曲。点击歌曲行尾的「加入歌单」即可选择已有歌单或新建。

- 持久化文件都在 `conf/` 下：`library.json`（扫描缓存）、`playlists.json`（歌单）、
  `favorites.json`（收藏）。删歌单只删歌单，不动音乐文件。

### 相关接口（自测用）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/library?q=&folder=&artist=&limit=` | 三选一过滤，都不给就是全部歌曲 |
| `GET` | `/api/folders` · `/api/artists` | 分组名 → 曲目数 |
| `GET` | `/api/playlists` | 歌单名 → 曲目数 |
| `POST` | `/api/playlists` | `{"name":"通勤"}` 新建歌单 |
| `DELETE` | `/api/playlists/{name}` | 删除歌单 |
| `GET` | `/api/playlists/{name}` | 歌单里的曲目 |
| `POST` | `/api/playlists/{name}/songs` | `{"song":"相对路径或歌名"}` 加入（歌单不存在则新建）|
| `POST` | `/api/playlists/{name}/remove` | `{"song":"..."}` 移出 |
| `POST` | `/api/player/{did}/play` | body 支持 `keyword` / `song` / `folder` / `artist` / `playlist` / `favorites` / `index`，可选 `shuffle`（true 随机 / false 顺序，不给则沿用当前模式）|

## 播放模式与语音范围

顺序、随机模式在队列末尾停止。全部循环会回到第一首，单曲循环只重放当前歌曲。切到随机时会打乱未播放的部分，切回顺序时恢复原始顺序。

本程序已移除语音点歌、语音切歌及语音修改队列。可选的语音轮询仅用于 AI 问答和结束 DLNA 投放。关闭语音轮询不会影响网页播放或投放。小爱音箱自身的原生语音功能由设备控制。兼容旧客户端的 `POST /api/player/{did}/play` 仍然是显式点播接口，查询请用 `GET /api/library?q=...`。

## AI 桥接（语音 → 接口 → HA 播报）

关键词命中就把这句话转发给外部 HTTP 接口，拿到回答后用 HA 的
`notify.send_message` 交给音箱播报。**原来的「正则匹配 → 调用 HA 服务」规则引擎已移除。**

### 配置（Web 界面「AI 桥接」页）

| 字段 | 说明 |
|---|---|
| 关键词 | 每行一个或用逗号分隔，命中即转发；句首的关键词会被自动剥掉（可连剥多个，如「问问小爱同学明天冷不冷」→「明天冷不冷」），剥完为空时原样转发。句中出现的关键词不剥，免得把问题本体改坏 |
| 接口地址 | 基址，服务端会请求 `{地址}/v1/chat`，如 `http://192.168.31.145:9901` |
| Bearer Token | 接口的 `Authorization` 令牌 |
| 等待回复上限 | 秒，客户端超时自动 +30s（接口自身 `timeout` 若更大以接口为准） |
| 请求口语短稿 | 带 `hint:"voice"`，让接口出口语稿（pi 会限制在 150 字内）；强烈建议开 |
| 播报实体 | HA 的 `notify.*` 实体，如 `notify.xiaomi_cn_2118828500_oh2_play_text_a_5_3` |
| 转发后提示语 | 命中转发后**立刻**播一句（默认「好的」），留空则不播 |

开关在「配置」页的**模块开关**里：`AI 语音桥接`（转发是否生效）与
`接入 Home Assistant（播报）`（播报需要 HA 地址 + 长期令牌）。

### 完整例子：接 pi HTTP Bridge

```bash
# 1) 拿到 pi 的 token（在跑 pi 的机器上）
python3 -c 'import json;print(json.load(open("/root/.pi/agent/http-bridge.json"))["token"])'
```

2) Web 界面填：接口地址 `http://192.168.31.145:9901`，Token 粘上面的值，
   播报实体 `notify.xiaomi_cn_2118828500_oh2_play_text_a_5_3`，关键词写 `问问`

3) 点「测试匹配」说一句「问问今天有哪些日程」→ 应显示命中并把 `今天有哪些日程` 作为转发内容；
   点「测试接口」可先验证接口本身；点「试播一句」验证 notify 实体。

4) 保存 → 应用并重启服务，然后对小爱说：

```
小爱同学，问问今天有哪些日程
```

音箱先说一声「好的」，接口返回后接着把回答播出来（接口慢时中间是静默的）。
回答里的 Markdown、代码块、表格、链接会被清掉再播；超过 400 字按句读截断。

### 相关 HTTP 接口（自测用）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/ai/status` | 关键词、地址、是否配了 token / 播报实体 |
| `POST` | `/api/ai/match` | `{"query":"问问今天天气","keywords":"问问"}` → 只试关键词匹配 |
| `POST` | `/api/ai/test` | `{"text":"你好","url":"...","token":"..."}` → 真调一次接口，返回 reply |
| `POST` | `/api/ai/speak` | `{"message":"测试播报"}` → 用当前配置播报一句 |

## HA 接管播放控制（暂停 / 继续 / 停止 + 状态）

音箱用**官方米家集成（Xiaomi Home）**接入 HA 后，HA 里会有对应的
`media_player` 实体。打开「配置 → 模块开关 → 用 HA 接管播放控制」，
再到「设备」页给每台音箱挑一个 HA 媒体实体，这台音箱的暂停/继续/停止
与状态读取就交给 HA，不再打小米云。

### 三条通道各自的分工

| 通道 | 走谁 | 说明 |
|---|---|---|
| 投递 URL | 小米 API | `play_by_url` / `play_by_music_url`。HA 实体没有 `PLAY_MEDIA` 能力位，`play_media` 调了不生效 |
| 暂停 / 继续 / 停止 | HA 实体 | `media_pause` / `media_play` |
| 状态读取 | HA 实体 | 读 `GET /api/states/<entity>`，替代每 5 秒一次的 `mina.player_get_status` |
| 音量 | HA 实体 | `volume_set`，**写完回读校验**，对不上就回落小米 API |
| DLNA 状态漂移修正 | HA 实体 | 与播放器共用同一份状态缓存，间隔从 10s 收到 `ha_poll_sec` |

未配置实体的音箱、或关掉开关时，全部照旧走小米 API（零回归）。

### 三个必须知道的实情

1. **「停止」没有对应的 HA 服务。** 官方集成给小爱的 media_player 只有
   `supported_features = 17469`（PLAY|PAUSE|PREV|NEXT|VOLUME_SET|VOLUME_MUTE|
   VOLUME_STEP），**没有 STOP(4096)**，所以 `media_stop` 在 HA 里是空转。
   停止只能用「断流 + `media_pause`」组合实现（音箱本来也不认云端停止指令）。
2. **暂停默认不断流。** 断过流音箱就没法"接着播"，HA 的 `media_play` 也就续不上。
   所以暂停只在「HA 指令确认没生效」时才掐流兜底；继续优先走 HA 原生续播，
   续不上才回落成重新投递整首。DLNA 投放收到暂停或停止时会断流，清空本次投放
   和下一项，并释放缓冲。要再次播放，需由投屏端重新设置媒体地址。
3. **播外部 URL 时音箱未必上报 `playing-state`。** 那样 HA 会一直显示 `idle`。
   因此代码只在「HA 见过这台在播」之后才采信它的 `idle`（否则队列会被误判打断）。
   同理，`media_player` 不提供播放进度，界面上的进度仍由本地计时负责。

### 音量为什么要回读

HA 的 `volume_level` 是 0~1，界面用的是 0~100，换算方向没问题，但不同型号的
换算基准未必一致（静音态下读出来的值也不可信）。所以 `set_volume` 写完立刻
回读一次：`|回读值 - 目标值| > max(5, 10%)` 就判定不可信，自动回落小米 API，
并在日志里写明"疑似量纲不一致"。这样最坏情况是"没生效"，而不是"被设成静音或爆音"。

### DLNA 这边的两个"轮询"

- `_poll_states`：核对音箱是否还在播、修正 DLNA 传输状态。**它已经是读 HA 状态**
  （没接 HA 时读小米 API），间隔也改成跟着状态源走：HA 2s（`ha_poll_sec`）、
  小米 10s。两处读取共用同一份 TTL 缓存，不会重复打 HA。
- SSDP 的 `alive` 广播（30s）：把自己公告到局域网，属于设备发现，不是状态轮询，
  与 HA 无关，保持原样。

### 相关接口（自测用）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/ha/media_players` | 列出 HA 里所有 media_player 实体（含当前状态） |
| `GET` | `/api/ha/state?entity_id=media_player.x` | 读单个实体，并给出映射后的播放状态 |
| `POST` | `/api/speakers` | `{"did":"...","ha_entity":"media_player..."}` 保存每台的实体 |

验证「播本地音乐时 HA 的 state 会不会变成 playing」，投一首歌后连着查：
`/api/ha/state?entity_id=media_player.xiaomi_cn_xxx_oh2`。

## 目录结构

```
app.py       FastAPI 入口、页面和路由注册
runtime.py   配置加载、设备会话、模块启动与关闭
api/         依赖注入、设备、扫码、配置与状态
core/        登录、音箱控制、队列、媒体和流管理
library/     曲库扫描、搜索、歌单及其 API
playback/    本机播放器、播放控制、双端跟随、文件服务
dlna/        SSDP、SOAP、渲染器、下载缓冲、音轨提取与渐进音频路由
airplay/     经典 AirPlay 接收、直播缓冲与 HTTP 路由
voice/       对话轮询、AI 分发、结束 DLNA 投放
ha/          HA 客户端、媒体实体、AI 桥接及其 API
web/         页面、音乐库、播放器、音频同步与共用样式
tests/       单元测试、音频与浏览器集成测试
```

新增功能可在独立目录定义 `APIRouter`，从 `api.deps.Runtime` 注入应用状态，在 `app.py` 注册。需要后台任务的模块由 `runtime.py` 管理启动和关闭。音箱投放用 `core.player.QueueItem`，实时源设置 `live=True` 并提供释放回调。音乐库扫描沿用 [XiaoMusic](https://github.com/hanxi/xiaomusic) 的本地曲库思路。

## 环境变量

所有 `MIBOX_*` 环境变量均可在 Web 界面配置（界面配置优先持久化在 `conf/config.json`）。

| 变量 | 说明 |
|---|---|
| `MIBOX_HOSTNAME` | 宿主机局域网 IP（必填） |
| `MIBOX_ACCOUNT` / `MIBOX_PASSWORD` | 小米账号密码 |
| `MIBOX_COOKIE` | `userId=xxx;passToken=xxx`，推荐 |
| `MIBOX_MI_DID` | 音箱 DID，逗号分隔多个 |
| `MIBOX_WEB_PORT` / `MIBOX_DLNA_PORT` | 端口 |
| `MIBOX_DEFAULT_VOLUME` | 音箱默认音量，范围 0–100，默认 20 |
| `MIBOX_ENABLE_DLNA` / `MIBOX_ENABLE_VOICE` / `MIBOX_ENABLE_HA` | 模块开关 |
| `MIBOX_ENABLE_AIRPLAY` | 启用 AirPlay 接收，默认关闭 |
| `MIBOX_AIRPLAY_NAME` / `MIBOX_AIRPLAY_PORT` | 接收器名称和控制端口，默认 MiBox / 5000 |
| `MIBOX_AIRPLAY_DID` | 单台目标音箱 DID，留空使用第一台启用的音箱 |
| `MIBOX_AIRPLAY_FORMAT` | 音箱接收格式，`auto`（默认）、`wav` 或 `mp3` |
| `MIBOX_AIRPLAY_DIRECT_URL` | 对 AirPlay 强制使用 `player_play_url` 投递，默认关闭 |
| `MIBOX_HA_URL` / `MIBOX_HA_TOKEN` | Home Assistant |
| `MIBOX_HA_CONTROL` / `MIBOX_HA_POLL_SEC` | 用 HA 实体接管播放控制 / HA 状态读取间隔（默认 2 秒） |
| `MIBOX_AI_ENABLED` | 开启 AI 桥接 |
| `MIBOX_AI_KEYWORDS` | 触发关键词，逗号分隔 |
| `MIBOX_AI_URL` / `MIBOX_AI_TOKEN` | 外部接口基址与 Bearer 令牌 |
| `MIBOX_AI_NOTIFY_ENTITY` | 播报用的 `notify.*` 实体 |
| `MIBOX_AI_TIMEOUT` / `MIBOX_AI_VOICE_HINT` | 等待上限（秒）/ 请求口语短稿 |
| `MIBOX_AI_ACK` | 转发后立刻播的提示语，默认「好的」，设为空串则不播 |
| `MIBOX_PULL_ASK_SEC` | 语音轮询间隔（秒，支持 0.5 步进），默认 1.5 |
| `MIBOX_VERBOSE` | 调试日志 |

## 已知限制

- 仅 `linux/amd64`。
- 播报统一走一个 `notify.*` 实体（多音箱场景下回答都从这台出来）；需要按音箱分发时再说。
- AI 接口故障/超时时会播一句「喵喵……它好像睡着了」，不会静默。
- AI 问答与语音停止投放依赖小米对话记录接口，接口变动会导致语音失效（播放与 DLNA 不受影响）。
