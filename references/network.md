# 网络环境详解

> 主流程是**按需探测**：默认直接下，某源失败时才 `netcheck.py --only <组>` 定点排查。
> 这里解释**为什么**要这么判，以及各平台怎么配。

## 零、什么时候才需要探测

**不要一上来就全测。** 网易云 / QQ / B 站在国内直连几乎总是通的，
全量体检（10 个源 + 代理枚举）实测 **23 秒**，而定点探一个组只要 **0.6 秒**。

| 触发时机 | 命令 |
|---|---|
| 网易云下载失败 | `netcheck.py --only netease` |
| QQ 下载失败 | `netcheck.py --only qq` |
| B 站下载失败 | `netcheck.py --only bilibili` |
| 下 YouTube 之前（唯一强依赖网络） | `netcheck.py --only youtube` |
| 装 yt-dlp 之前 | `netcheck.py --only pip --only github` |
| 全面排障 | `netcheck.py --all --proxy` |

`--only` 接组名，会展开成该源真正需要的主机（API + CDN）。
**代理枚举只在 YouTube 组下自动触发** —— 别的源用不上代理，
而每个候选的 CONNECT 往返 + 实连 TLS 是最贵的一段，跟任务无关就不做。

## 一、被墙的四种表现（实测）

判定错误源时，**症状决定了原因**。别把所有失败都叫「网络问题」。

| 症状 | 判据 | 真实原因 | 该做什么 |
|---|---|---|---|
| DNS 解析失败 | `dns_fail` | 域名被污染 / DNS 劫持 | 换 DNS / 走代理 |
| TCP 连不上 | `tcp_blocked` | 端口被重置 | 走代理 |
| **TLS 握手超时** | `tls_blocked` | **SNI 阻断**（最典型的墙） | 走代理 |
| TLS 成功、请求被重置 | `http_blocked` | 应用层过滤 / 路径级阻断 | 换路径或走代理 |

### 大陆直连 YouTube 的实测表现

```
$ openssl s_client -connect www.youtube.com:443 -servername www.youtube.com
...:error:0A000126:SSL routines:ssl3_read_n:unexpected eof while reading
```

```
DNS  www.youtube.com -> 185.45.5.35     ✅ 解析成功
TCP  www.youtube.com:443 -> 可连接      ✅ 端口通
TLS  www.youtube.com:443 -> 超时        ❌ 握手被重置
```

**所以「端口能连」完全不能证明 YouTube 可用。** 只探 TCP 会得出「可以下」的错误结论，
然后在真正下载时反复超时，浪费大量时间。

同理，`pypi.org` 根路径返回 200，但 `/simple/yt-dlp/` 被重置。
**探真实业务路径，不要探根路径。**

### 4xx 不算被墙

B 站 API 返回 **412**、CDN 返回 **403/959**，都说明请求**到达了服务器**。
只有传输层失败（重置、超时、EOF）才算不可达。

`netcheck.py` 因此把 412 记为 `ok`，并附上 `http HTTP 412` —— 这是准确判定，
不是 bug。B 站的 412 是**缺 cookie**，不是被墙，处理方式见 `edge-cases.md`。

## 二、代理怎么找

### 自动枚举的顺序

1. **环境变量**：`HTTPS_PROXY` / `https_proxy` / `ALL_PROXY` / `all_proxy` / `HTTP_PROXY` / `http_proxy`
2. **系统设置**
   - Windows：注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings`
     的 `ProxyEnable` + `ProxyServer`
   - macOS：`scutil --proxy`（解析 `HTTPProxy` / `HTTPPort`）
   - Linux：`gsettings get org.gnome.system.proxy.http host/port`
3. **常见本地端口**：7890 / 7891 / 7892 / 7897 / 1080 / 1081 / 1086 / 10808 / 10809 /
   7898 / 8888 / 8889 / 20171 / 33210 / 4780 / 6152 / 6153 / 1087

### 端口开着 ≠ 代理

**实测**：本机的 code-server 监听 `127.0.0.1:8888`，端口是通的，但对任何请求回：

```
HTTP/1.0 404 Not Found
Content-Type: text/plain; charset=utf-8
```

如果只看「端口开着」就把它当代理，yt-dlp 会拿着这个代理去连 YouTube，
失败原因还会被误报成「YouTube 被墙」——**把代理配错和网络不通混为一谈**。

所以每个候选都要过 **CONNECT 验证**：

```
CONNECT www.youtube.com:443 HTTP/1.1
Host: www.youtube.com:443
```

必须返回 `HTTP/1.1 200`。否则标记 `skipped=not_a_proxy`，直接跳过。

**凭据保护**：代理环境变量可能包含用户名、密码或 URL 查询令牌。`netcheck.py` 与 YouTube 诊断输出会将它们从日志和 JSON 中剥离，只保留协议、主机和端口；真实代理值仅在进程内用于连接。

### SOCKS 代理

`http://` 前缀走 HTTP CONNECT；`socks5://` 前缀需要 yt-dlp 自带的 SOCKS 支持。
`netcheck.py` 对 SOCKS 端口只验证端口可连接（不发 CONNECT），因为 HTTP 探测协议不适用。

## 三、yt-dlp 在各平台的安装

```bash
# 有 pip
pip install yt-dlp

# 国内网络（pypi 被挡）
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple yt-dlp
pip install -i https://mirrors.aliyun.com/pypi/simple yt-dlp

# 不想用 pip：下载独立二进制
# https://github.com/yt-dlp/yt-dlp/releases
```

`dl_common.find_ytdlp()` 按顺序找：

1. PATH 上的 `yt-dlp` 命令
2. `python3 -m yt_dlp`（实际执行一次 `--version` 验证）
3. 各平台常见安装目录（WinGet / scoop / homebrew / `~/.local/bin` …）

`netcheck.py` 会打印 `TOOL|yt-dlp|<路径>`，找不到就是 `NOT INSTALLED`。
（这条只在 YouTube 组下打印 —— 别的源用不到 yt-dlp，省一次子进程调用。）

### yt-dlp 报 "Sign in to confirm you're not a bot"

这是 YouTube 对**匿名数据中心 IP**的风控。降级链（`youtube.py` 自动跑）：

1. 直连
2. 每个代理
3. 每个代理 × 浏览器 cookies（`--cookies-from-browser edge|chrome|brave|firefox`）
4. 每个代理 × 备用 player client（`android` / `ios` / `tv` / `web_safari`）

```bash
# 手工指定 cookies 文件
python3 youtube.py --url "..." --cookies /path/to/cookies.txt

# 手工指定浏览器
python3 youtube.py --url "..." --cookies-from-browser edge
```

**浏览器 cookies 读不出来时**：Edge/Chrome 在运行时会锁住 cookie 库。
完全退出浏览器再试。

### 地区限制

```
ERROR: ... is not available in your country
```

用对应地区的代理。yt-dlp 还支持：

```bash
--geo-bypass-country CN     # 声明你在哪个国家
--geo-verification-proxy    # 用另一个代理做地理校验
```

## 四、其他源的网络要求

| 源 | 需要的头 | 不要的头 |
|---|---|---|
| 网易云（GD Studio） | `User-Agent`（**缺了 403**） | — |
| 网易云媒体 CDN | `Referer: https://music.163.com/` | — |
| QQ 音乐 API | `User-Agent` | — |
| QQ 音乐媒体 | `Referer: https://y.qq.com/` | — |
| **B站 JSON API** | `User-Agent` + `Cookie: buvid3=...` | **`Referer`（带了就 412）** |
| B站媒体 CDN | `Referer: https://www.bilibili.com/`（**缺了 403**） | — |

**B 站这条是反直觉的**：JSON API 必须**不带** Referer，媒体下载必须**带**。
原 PowerShell 版本给 API 也带了 Referer，所以一直 412。

### B站 buvid3 从哪来

```
GET https://api.bilibili.com/x/frontend/finger/spi
→ {"code":0,"data":{"b_3":"...infoc","b_4":"..."}}
```

`b_3` 就是 `buvid3` 的值。脚本的 `get_buvid3()` 会取并缓存 1 小时。

412 是**频率相关**的：同一个 URL 同一个 cookie 可以连着 10 次 200，第 11 次 412。
**解法是换一个新 buvid3 重试，不是等**。脚本的 `bili_json()` 做的就是这件事。

## 五、什么时候该放弃 YouTube

| 情况 | 判断 | 动作 |
|---|---|---|
| `netcheck` 报 `tls_blocked` 且没找到可用代理 | 这台机器此刻下载不了 YouTube | **直接转 B站/网易云**，并说明原因 |
| 代理能找到但 yt-dlp 仍 `network` | 代理是「透明代理」但没覆盖 TCP/443 | 换代理端口或协议 |
| `bot_check` 且无浏览器 cookies | 这台机器没有可用的登录态 | 试备用 player client；仍不行就转源 |
| 连续 3 个策略都失败 | 不是操作问题 | **停止重试**，转源并在回报里说明 |

**在死路上死磕是最贵的失败模式。** YouTube 的可用性由网络决定，不是由技巧决定。
