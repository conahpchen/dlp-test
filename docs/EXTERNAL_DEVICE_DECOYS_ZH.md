# 外部设备行为触发与本机投放

A 运行已有蜜网、Dashboard、DWS 和模型控制面，并额外启动只绑定私网的设备 API。B 的授权采集器把行为归类后提交给 A。A 异步决定使用预置蜜饵还是调用模型，基于 DWS 校验实体、关系和输出，再把任务交给 B。B 使用自己的本地执行器落地，只在 B 创建诱饵文件或隔离 HTTP 实例。

## 在 A 启用 API

1. 在私网开放 A 的 TCP 8445，仅允许已登记 B 的来源访问。原有 Dashboard 和控制面端口维持现有绑定。
2. 准备独立的 TLS 目录，包含 `server.pem`、`server.key` 和用于验证设备客户端证书的 `client-ca.pem`。服务端证书须覆盖 B 使用的私网域名或 IP。把给 B 签发的客户端证书和私钥交给 B。建议每台设备独立签发，在 A 使用专用设备 CA。
3. 在另一个目录内创建 `devices.json`。两个目录及其中必要文件须允许容器 UID 10001 读取，并限制其他账户的访问。每台设备使用独立的随机令牌，可通过 `openssl rand -hex 32` 在受控终端生成。下例中的值仅作占位。

   ```json
   {
     "device-b": {"token": "<独立随机令牌>", "http": true}
   }
   ```

   `http` 省略时只允许下发文件。支持 1–32 台登记设备。轮换或撤销登记后重启 `external-api`。

   启用 rootless Docker 或用户命名空间映射时，宿主机上的文件 ACL 需要授权给容器 UID 10001 对应的宿主 UID。目录须可遍历，证书、服务端私钥和登记文件须可读。普通 Docker 且未配置用户命名空间映射时，宿主 UID 10001 可直接使用。启动日志中的 `PermissionError` 表示要检查这个映射和文件权限。

4. 在 A 的 Compose 环境文件增加以下配置。

   ```dotenv
   HONEYNET_EXTERNAL_PRIVATE_BIND=10.0.0.10
   HONEYNET_EXTERNAL_TLS_DIR=/etc/honeynet/external-tls
   HONEYNET_EXTERNAL_DEVICES_DIR=/etc/honeynet/external-devices
   ```

5. 在仓库根目录构建同版本镜像并追加 overlay。如果 A 已使用 `compose.split-ops.yaml`，保留原项目名和原 Compose 文件参数，将下例第一个 `-f` 指向该文件。

   ```bash
   docker build -f deploy/docker/Dockerfile -t dlp-honeynet-app:local .
   docker compose --env-file deploy/docker/.env \
     -f deploy/docker/compose.yaml -f deploy/docker/compose.external-ops.yaml up -d
   ```

设备 API 有独立的状态卷与网络，不挂载 DWS、管理凭据或模型密钥。A 的控制进程消费队列，Dashboard 只读同一设备任务卷。请将设备任务卷纳入 A 的备份范围，并单独管理 TLS 材料和设备登记文件。

## 在 B 启动执行器

B 需要 A 的设备 API 地址、服务端 CA、自己的客户端证书及同名私钥、设备令牌。借用同版本仓库，在独立服务账号下安装 Python 3.12 和 `requirements.txt`。服务进程只需要读取自己的凭据，写入专用状态目录；该目录必须归它所有，权限为 `0700`。另外给采集器配置与 B 相同的设备身份，用于上报和按需获取可交付链接。

```dotenv
HONEYNET_EXTERNAL_ENDPOINT=https://ops.internal.example:8445
HONEYNET_EXTERNAL_DEVICE=device-b
HONEYNET_EXTERNAL_CA=/etc/honeynet-device/server-ca.pem
HONEYNET_EXTERNAL_CERT=/etc/honeynet-device/client.pem
HONEYNET_EXTERNAL_KEY=/etc/honeynet-device/client.key
HONEYNET_EXTERNAL_TOKEN_FILE=/etc/honeynet-device/token
HONEYNET_EXTERNAL_AGENT_STATE=/var/lib/honeynet-device
```

在已载入这些环境变量的 B 服务会话运行以下命令。对外投放时，通过 B 已有、受控的反向代理将 `/decoys/` 转发到这个本机监听器。关闭该路径的访问日志或对路径中的 Canary 脱敏。

```bash
python -m uvicorn research.external_agent:app \
  --host 127.0.0.1 --port 8094 --no-access-log --no-proxy-headers
```

如需创建 HTTP 蜜罐，在 B 同时配置 `HONEYNET_EXTERNAL_AGENT_HTTP=1`，并为该账号使用专用 rootless Docker daemon，预拉取批准的固定摘要 Nginx 镜像。设置 `HONEYNET_L3_HTTP_IMAGE` 和 `HONEYNET_L3_STATE_DIR`。后者用短绝对路径，以免超出 Unix socket 路径限制。新实例使用 `network=none`、无宿主端口映射。B 的轻量网关通过本地 socket 检查和访问它。同一运行器同时支持一个独立 HTTP 实例。容器镜像、执行命令、挂载位置与开放端口均由部署配置控制。

## 调用与验证

在 B 的采集器中，基于可信探针的结论生成事件。当前接收 `config_read`、`log_read`、`document_read` 和 `service_probe` 四种分类。请求里只传设备自己的会话 ID、事件 ID 和分类。B 要为同一会话保留稳定 ID；不同设备恰好上报相同 ID 时也会各自处理。WAF、EDR 和 VPC Flow 的原始日志不直接贴到这个 API，需要采集器先归类。

| 方法与路径 | 用途 |
| --- | --- |
| `POST /v1/external/events` | 用客户端证书、`X-Device-ID` 与 `Authorization: Bearer …` 提交事件，例如 `{"event_id":"evt-00001","session":"session-01","activity":"config_read"}`。返回 202，达到门槛时返回任务 ID。 |
| `GET /v1/external/jobs` | 取回本机已生成且仍有效的任务。B 的执行器会轮询这个接口。 |
| `POST /v1/external/jobs/{job_id}/receipt` | B 的执行器回报已部署、部署失败或首次命中。 |

连续提交两条相同会话、不同事件 ID 的 `config_read`，在 Dashboard 的「外部设备投放」确认出现任务。第一次同类配置或日志行为使用预置蜜饵；在五分钟内继续探索或达到其他类型的触发门槛时可交给模型。连续故障或输出校验失败时，会回退到预置文件；模型给出不确定判断时会跳过。配置和日志行为在 30 分钟内每个设备会话最多创建两个任务，其他行为也使用相同任务上限。可用容量内，只有已授权设备上的服务访问行为能允许模型选择 HTTP 实例。

确认 B 上出现 `$HONEYNET_EXTERNAL_AGENT_STATE/<job_id>/maintenance-reference.txt`，或在允许 HTTP 的情况下看到隔离实例运行。执行器会回传投放回执。要把诱饵交给 B 上对应的访客，由 B 的受控业务或探针根据原任务关联发布 `/decoys/<job_id>/<canary>` 链接；路径可从已认证任务接口取得。链接在投放回执后可用，投放最长保留 15 分钟。访问正确链接后，Dashboard 会收到首次命中时间。直接读取宿主机文件不会产生链接核验回执。

提交超时后保留原事件 ID 重试。相同事件不会重复生成任务。B 与 A 断线时，已经落地的内容仍可在有效期内访问，待回执可恢复后补传。到期时 B 停止接待并清理本地文件或销毁对应实例。文件落地范围仅限 B 的专用目录。接入真实业务的采集规则和诱饵链接投放点须由该业务的维护方配置。

上线验收时，在 A、B 实机分别检查私网连通和证书权限。使用 B 上实际安装的采集器完成一次行为上报和原会话链接投放。正常访问链接后，核对控制台中的事件 ID、投放设备、DWS 版本、部署回执和首次命中。停掉 A 的设备 API 后再验证已投放内容的访问及回执补传。

## 虚拟环境验收记录

2026-12-05 使用 Docker Engine 29.9.2、Compose 2.40.3，从分支源码构建完整应用镜像。A 的初始化、设备 API、控制面和 Dashboard 使用该镜像分阶段运行，切换阶段保留命名卷。B 使用独立进程、本地状态目录和受支持的隔离 HTTP 运行器。

| 验证步骤 | 实测结果 |
| --- | --- |
| 使用有效设备证书和令牌上报三组访客行为 | 全部受理。缺少证书的连接在 TLS 层被拒绝，令牌无效返回 401，设备 API 无法访问控制面路由。 |
| 控制容器从持久卷消费任务 | 产生一个预置配置文件、一个真实 DeepSeek 生成的文件、一个真实 DeepSeek 选择的 HTTP 实例任务。 |
| B 端落地并从访客会话访问 | 两份文件在 B 本地可见。HTTP 实例使用 `network=none` 且没有宿主端口映射。原会话打开三份诱饵，其他会话看不到链接，错误 Canary 返回 404。 |
| 读取 Dashboard | 管理员读到三条投放记录，三条均有部署确认和首次 Canary 命中。 |

该记录覆盖单个虚拟环境中的分阶段容器联调。目标两台设备的并发部署、实际采集器和网络策略要按上线验收步骤验证。
