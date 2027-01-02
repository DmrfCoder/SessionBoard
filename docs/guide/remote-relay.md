# 远程访问、扫码配对与自建中继部署指南（含 M3-5）

塔台通过 **端到端加密（E2EE）中继** 让你在脱离局域网的任意网络（4G/5G、公司 Wi-Fi、高铁热点）下，直接用手机或平板浏览器控制家里的 Mac，**控制端无需装 App，也无需挂代理**。

> 相关文档：[权限档位与远程上限](permissions.md) · [飞书通知与卡片审批](feishu.md) · [中继协议规范 v1](../design/relay-protocol.md) · [中继网页外壳设计](../design/relay-web-shell.md)

---

## 1. 手机扫码配对（30 秒完成）

1. 在电脑端打开塔台 **设置页 → 远程访问与设备**，开启「启用远程访问」，等待状态指示变为 **已连接到中继**。
2. 点击 **「新增设备 / 显示配对二维码」**：
   - 二维码中包含一个 **128 位一次性随机配对密钥**，放在 URL 的 `#` 片段中（`https://<中继域名>/pair#v=1&a=...&s=...`），浏览器打开时绝不会把 `#` 片段发给中继服务器，且页面加载后会立刻用 `history.replaceState` 从地址栏抹除；
   - 二维码有效期 **10 分钟**，且**单次有效**。
3. 用你打算日常使用的浏览器扫描二维码（例如 Safari、Chrome、微信扫一扫或飞书扫一扫），点击页面上的 **「开始配对」**。
4. **核对 6 位数字校验码**：
   - 手机页面与电脑端看板弹窗会同时显示一组 **6 位数字校验码**（如 `482 917`）与设备名称；
   - 确认两边数字逐位一致后，在电脑上（或在一台已配对的设备上）点击 **「允许配对」**；
   - 若发现陌生设备发起请求或数字不一致，直接点 **「拒绝」**。
5. 配对完成后，手机浏览器会把由 WebCrypto 生成的**不可导出 P-256 长期私钥**存入本机 IndexedDB，之后直接打开 `https://<中继域名>/` 即可秒连你的 Mac。

---

## 2. 各类手机与内置浏览器注意事项

- **按浏览器独立配对**：微信内置浏览器、飞书内置浏览器、iOS Safari、Android Chrome 的 IndexedDB 存储彼此隔离。**在哪个浏览器扫码，就在哪个浏览器里使用**。如果你经常点击飞书卡片里的「打开会话」按钮，建议直接用飞书扫一次码完成配对。
- **iOS Safari 与「添加到主屏幕」**：
  - Safari 的 ITP 策略可能会清理超过 **7 天未打开** 的普通网页 IndexedDB 数据；如遇清理，重新打开页面会清晰提示「需要先在电脑上扫码配对」而非报错；
  - 建议在 Safari 中点击分享按钮 → **「添加到主屏幕」**，并允许持久存储（`navigator.storage.persist()`）。注意添加到主屏幕后的独立 Web App 与 Safari 普通标签页存储隔离，首次打开主屏幕图标时需再扫一次码。
- **隐私 / 无痕模式与 iOS 锁定模式**：若浏览器禁用 IndexedDB，塔台会自动退回内存临时存储并提示「关闭页面后需要重新扫码」，本次会话仍可正常加密使用。
- **多台 Mac 管理**：同一个手机浏览器可以同时配对多台电脑（每台电脑独立一把设备密钥），顶部状态条下拉即可随时切换。
- **切后台与弱网重连**：手机锁屏、切地铁基站或电脑休眠唤醒后，网页状态条会显示重连倒计时并自动重做前向保密握手；无需刷新页面。

---

## 3. 设备管理、权限收敛与随时撤销

- **改名与撤销**：在电脑端 **设置页 → 远程访问与设备** 中可查看全部已配对设备名称、配对时间与最近活跃时间；点 **「撤销」** 后，该设备正在进行的加密连接会被立刻断开，并且无法再用旧密钥重新握手。
- **远程接口二次白名单**：中继连接器在电脑本地对每一条远程请求执行严格路径白名单，仅放行看板业务接口，一律拒绝 `/internal/*`、`/auth/*`、设备管理与敏感配置写接口（返回 `403`）。
- **远程开关与上限**：默认不允许远程修改全局设置，且可在 [权限档位指南](permissions.md) 中配置 `remote_cap` 限制手机端能批准的最高权限档位。
- **重置本机身份密钥**：如怀疑电脑备份泄露，可在设置页执行「重置本机远程身份」，旧 `agent_id` 与所有已配对设备会立即失效，需重新扫码。

---

## 4. 端到端加密透明说明与外壳哈希核验

- **密码学套件（v1）**：外层全程 TLS 1.3 / HTTPS + WSS；内层采用 **ECDH P-256 + ECDSA P-256 + HKDF-SHA256 + AES-256-GCM**（每次连接带临时密钥前向保密），兼容国内微信/飞书/Safari/鸿蒙等主流内置浏览器内核。
- **已知安全边界**：控制端网页由中继域名下发，因此「中继看不到明文」依赖于线上分发的静态前端代码与开源源码一致。我们通过三项措施保障可审计性：
  1. 网页外壳源码完全开源，且构建**逐字节可复现**（不含时间戳、随机盐或本机路径，不做混淆压缩）；
  2. `index.html` 对全部脚本与样式表都写入了完整的 Subresource Integrity 属性（`integrity="sha256-..."`）；
  3. 每次发版同步公开 `SHA256SUMS` 与 `files.json`，你可随时自行复现并核对线上文件：
     ```sh
     # 从对应 release tag 复现静态外壳并核对哈希
     make web-deps && make build-shell
     cd build/shell && sha256sum -c SHA256SUMS
     ```

---

## 5. 自建中继与静态外壳完整部署指南（M3-5）

如果你希望把中继流量完全留在自己的云服务器或公司内网中，可以独立部署中继服务端与静态网页外壳，再将电脑端塔台的「中继地址」指向你自己的域名。

### 5.1 前置条件

- 一台拥有公网 IP（或企业内网可达）的 Linux 服务器（1 核 1 GB 即可轻松承载个人及小团队连接）；
- 一个已解析到该服务器的域名（如 `relay.your-domain.cn`，国内云主机需完成 ICP 备案）及有效 TLS 证书（如 Let's Encrypt / 阿里云免费 SSL 证书）；
- 已安装 `nginx`（1.18+）与 `systemd`。

### 5.2 第 1 步：构建可复现的静态网页外壳

在你的构建机（或本仓库检出目录）中执行：

```sh
# 1. 安装锁定的唯一前端构建依赖（esbuild）
make web-deps

# 2. 构建严格 CSP 的中继静态外壳（默认输出到 build/shell/）
make build-shell

# 3. 核对产物完整性
cd build/shell
sha256sum -c SHA256SUMS
cat csp.txt
```

`build/shell/` 产物包含：
- `index.html`（无内联脚本与内联样式，所有外链均带 `integrity="sha256-..."`）
- `assets/board-<hash>.css`、`assets/shell-<hash>.js`、`assets/board-<hash>.js`、`assets/vendor/*.js`
- `licenses/*`、`csp.txt`、`SHA256SUMS`、`files.json`

将 `build/shell/` 同步至服务器的 `/srv/tatai/web/`（权限只读即可）：

```sh
sudo mkdir -p /srv/tatai/web
rsync -av --delete build/shell/ user@your-server:/srv/tatai/web/
```

### 5.3 第 2 步：运行中继转发进程（监听本机回环端口）

按公开的 [中继协议规范 v1](../design/relay-protocol.md)（第 9 节外层信封与路由契约）运行你的中继服务（或官方中继二进制），使其仅监听本机回环地址（例如 `127.0.0.1:8787`），暴露两条 WebSocket 路径：

- `/v1/agent`：接受电脑端塔台的出站 WSS 长连接（执行 `CHALLENGE` 签名认证）；
- `/v1/client`：接受手机浏览器外壳的 WSS 连接（按 `agent_id` 与信封头路由密文帧，不解包业务密文）；
- 可选 `/healthz`：仅限内网探活。

示例 `systemd` 服务单元 `/etc/systemd/system/tatai-relay.service`：

```ini
[Unit]
Description=Tatai E2EE Relay Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=tatai
Group=tatai
Environment=TATAI_RELAY_LISTEN=127.0.0.1:8787
Environment=TATAI_RELAY_HOSTS=relay.your-domain.cn
Environment=TATAI_RELAY_MAX_DEVICES=10
ExecStart=/usr/local/bin/tatai-relay
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

启用并检查状态：

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now tatai-relay
sudo systemctl status tatai-relay
```

### 5.4 第 3 步：配置 Nginx（TLS + 严格 CSP + WebSocket 透传）

创建 `/etc/nginx/conf.d/tatai-relay.conf`（将 `relay.your-domain.cn` 与证书路径替换为你的实际值；`Content-Security-Policy` 必须与 `build/shell/csp.txt` 完全对齐）：

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 80;
    listen [::]:80;
    server_name relay.your-domain.cn;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name relay.your-domain.cn;

    ssl_certificate     /etc/letsencrypt/live/relay.your-domain.cn/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/relay.your-domain.cn/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_session_timeout 1d;
    ssl_session_cache   shared:TataiSSL:10m;

    root /srv/tatai/web;
    index index.html;

    # 强制严格安全响应头（与 build/shell/csp.txt 一致，替换 <relay-host> 为真实域名）
    set $tatai_csp "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; frame-src 'self' blob:; connect-src 'self' wss://relay.your-domain.cn; manifest-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; upgrade-insecure-requests";

    add_header Content-Security-Policy $tatai_csp always;
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Referrer-Policy "no-referrer" always;
    add_header Cross-Origin-Opener-Policy "same-origin" always;
    add_header Cross-Origin-Resource-Policy "same-origin" always;
    add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;

    # 1. 中继 WebSocket 端点（电脑端 /v1/agent 与浏览器端 /v1/client）
    location ~ ^/v1/(agent|client)$ {
        proxy_pass http://127.0.0.1:8787;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;

        # 关闭缓冲，保障实时事件流与保活心跳低延迟
        proxy_buffering off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        client_max_body_size 16m;
    }

    # 2. 带内容哈希的静态资源：1 年不可变长缓存
    location /assets/ {
        expires 1y;
        add_header Cache-Control "public, max-age=31536000, immutable" always;
        add_header Content-Security-Policy $tatai_csp always;
        add_header X-Content-Type-Options "nosniff" always;
        try_files $uri =404;

        location ~ ^/assets/(?:vendor/mermaid-|mermaid-frame-)[0-9a-f]+\.(?:js|css)$ {
            add_header Cache-Control "public, max-age=31536000, immutable" always;
            add_header X-Content-Type-Options "nosniff" always;
            add_header Cross-Origin-Resource-Policy "cross-origin" always;
            add_header Access-Control-Allow-Origin "*" always;
            try_files $uri =404;
        }
    }

    location ~ ^/(?:.+/)?mermaid-frame\.html$ {
        add_header Cache-Control "no-store" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Content-Security-Policy "default-src 'none'; script-src https://relay.your-domain.cn; style-src 'unsafe-inline' https://relay.your-domain.cn; img-src data: blob:; font-src data:; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors https://relay.your-domain.cn" always;
        try_files /mermaid-frame.html =404;
    }

    # 3. 公开的构建校验清单与第三方许可证（便于用户独立验签）
    location = /SHA256SUMS { default_type text/plain; expires -1; }
    location = /files.json { default_type application/json; expires -1; }
    location /licenses/    { expires 1h; try_files $uri =404; }

    # 4. SPA 路由回退（/、/pair、/tasks/<id> 均由不缓存的 index.html 承接）
    location / {
        expires -1;
        add_header Cache-Control "no-store" always;
        add_header Content-Security-Policy $tatai_csp always;
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Referrer-Policy "no-referrer" always;
        try_files $uri /index.html;
    }
}
```

部署在 `/tower` 时，用 `node web/build.mjs --shell --base-path /tower --out build/shell-tower` 构建。浏览器首次遇到 Mermaid 代码块时才加载 `/tower/mermaid-frame.html`。该帧在不透明沙箱中用匿名 CORS 请求三个带内容哈希的公开资源，浏览器直接校验实际使用的响应字节是否匹配标签中的 SHA-256 SRI。

以下配置适用于 `https://jofun.net/tower/`，站点根目录为 `/srv/tower/root`。将 Mermaid 资源正则嵌套在现有的 `location ^~ /tower/assets/` 中，否则 Nginx 会跳过同级正则。两个预览帧路由与静态资源路由同级，使用各自的 CSP，且不下发 `X-Frame-Options`。Mermaid 帧的脚本、样式及父页面使用显式站点来源，兼容 Safari 与 iOS WKWebView。

```nginx
location ^~ /tower/assets/ {
    add_header Cache-Control "public, max-age=31536000, immutable" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Cross-Origin-Resource-Policy "same-origin" always;
    try_files $uri =404;

    location ~ ^/tower/assets/(?:vendor/mermaid-|mermaid-frame-)[0-9a-f]+\.(?:js|css)$ {
        add_header Cache-Control "public, max-age=31536000, immutable" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Cross-Origin-Resource-Policy "cross-origin" always;
        add_header Access-Control-Allow-Origin "*" always;
        try_files $uri =404;
    }
}

location ~ ^/tower/(?:.+/)?preview-frame\.html$ {
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Content-Security-Policy "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob: data: https:; style-src 'unsafe-inline' blob: data: https:; img-src data: blob: https: http:; font-src data: blob: https:; media-src data: blob: https:; frame-src blob: data:; child-src blob: data:; connect-src 'none'; frame-ancestors https://jofun.net" always;
    try_files /tower/preview-frame.html =404;
}

location ~ ^/tower/(?:.+/)?mermaid-frame\.html$ {
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Content-Security-Policy "default-src 'none'; script-src https://jofun.net; style-src 'unsafe-inline' https://jofun.net; img-src data: blob:; font-src data:; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors https://jofun.net" always;
    try_files /tower/mermaid-frame.html =404;
}
```

发布后在 iOS Safari 和飞书内置浏览器打开含 Mermaid 图表的会话，确认预览成功、帧和三个资源均返回 HTTP 200，且主页面继续使用原有严格 CSP。

### 5.5 第 4 步：上线前校验与接入桌面端

1. 校验 nginx 配置并重载：
   ```sh
   sudo nginx -t && sudo systemctl reload nginx
   ```
2. 核对服务器上的外壳哈希与安全响应头：
   ```sh
   (cd /srv/tatai/web && sha256sum -c SHA256SUMS)
   curl -fsSI https://relay.your-domain.cn/ | grep -iE 'content-security-policy|strict-transport-security|referrer-policy'
   ```
3. 在 Mac 的塔台 **设置页 → 远程访问与设备** 中，将「中继地址」改为 `wss://relay.your-domain.cn`（网页地址自动使用同源 `https://relay.your-domain.cn`），保存后点击重连即可扫码配对使用。
