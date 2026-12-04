# Docker Compose 部署

外部设备自动投放使用独立的私网 API 和本地执行器，见[外部设备行为触发与本机投放](EXTERNAL_DEVICE_DECOYS_ZH.md)。

本手册用于在一台 Linux 主机上启动 Web/OA、模拟 AI API、模拟 MySQL、Cowrie SSH、DWS、控制面和 Dashboard。控制面和访客服务使用独立的容器网络。Dashboard 在宿主机上仅绑定回环地址，控制 API 仅在容器管理网监听。

## 1. 启动

准备 Docker Engine 和 Docker Compose V2。部署文件使用命名卷子路径挂载和 `up --wait`，已使用 Engine 29.9.2 和 Compose 2.40.3 验证。

```bash
cp deploy/docker/.env.example deploy/docker/.env
chmod 600 deploy/docker/.env
```

在 `deploy/docker/.env` 为 `HONEYNET_DASHBOARD_PASSWORD`、`HONEYNET_CONTROL_TOKEN` 和 `HONEYNET_MYSQL_PASSWORD` 填写三个独立值。然后从仓库根目录运行以下命令。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml up --build --wait
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml ps
```

| 入口 | 默认位置 |
| --- | --- |
| OA 与模拟 AI API | `http://127.0.0.1:8080/` |
| Cowrie SSH | `127.0.0.1:2222` |
| 模拟 MySQL | `127.0.0.1:3307` |
| Dashboard | `http://127.0.0.1:8082/`，用户名 `operator` |

对接访客网时，将 `HONEYNET_PUBLIC_BIND` 设为宿主机的访客网地址，并在防火墙上仅放行所需访客端口。远程运维通过管理网中的 SSH 隧道访问 Dashboard。Compose 使用持久化卷存储 DWS、Cowrie 投影和日志，更新服务前按部署实施手册备份状态。

## 2. 启用可选功能

- **真实模型与自动生成**。填写 `RESEARCH_MODEL_BASE_URL`、`RESEARCH_MODEL` 和 `RESEARCH_MODEL_API_KEY`，然后设置 `RESEARCH_AUTOMATIC_DECOYS=1` 并重新应用 Compose 配置。真实模型密钥仅进入控制容器。模型超时、推理和 token 预算参数见环境变量示例。
- **合成员工**。提供合成员工凭据、Cowrie 账号文件及已核验的 SSH 主机公钥文件，启动时追加 `-f deploy/docker/compose.employees.yaml --profile employees`。Cowrie 账号和 SSH 主机公钥文件的变量名见该配置。
- **数据发布**。DWS 发布 worker 随 Web 容器启动。场景激活时，控制面通过内部探测服务核验访客路由，发布状态和记录可在 Dashboard 的「场景发布」查看。此 Compose 配置提供固定的访客协议入口及其内置场景能力。

### Kafka 日志导出

追加 Kafka 配置后，Cowrie、Web、模拟 AI、MySQL 和 Canary 核验事件先写入持久卷，再由独立容器发往 Kafka。MySQL 记录查询类别、结果和会话，SSH 命令记录允许的动词。写入导出队列之前，系统剔除原始命令参数、SQL、对话正文、口令、凭据哈希与完整 Canary。Canary 的指纹可用于关联交付和后续命中。当前导出覆盖配置启用后的新事件。

在仓库之外准备专用配置目录，例如 `/etc/honeynet/kafka`。其中的 `client.json` 由导出容器只读挂载，文件和证书只授权部署管理员及容器 UID 10001 读取。下例使用双向 TLS，证书文件路径为容器内路径。

```json
{
  "bootstrap.servers": "broker-a.lab.example:9093,broker-b.lab.example:9093",
  "security.protocol": "SSL",
  "ssl.ca.location": "/kafka/ca.pem",
  "ssl.certificate.location": "/kafka/client.pem",
  "ssl.key.location": "/kafka/client.key"
}
```

公司 Kafka 使用 `SASL_SSL` 时，在该文件配置集群要求的 `sasl.mechanism`、账号和密码，以及验证 Broker 所需的 CA。为生产者配置目标 Topic 的写入权限及 Kafka 幂等发布所需权限。Topic 由 Kafka 管理员预先创建，默认 `honeynet.events.v1`。

```bash
export HONEYNET_KAFKA_CONFIG_DIR=/etc/honeynet/kafka
docker compose --env-file deploy/docker/.env \
  -f deploy/docker/compose.yaml -f deploy/docker/compose.kafka.yaml up -d --build --wait
```

Kafka 按会话分区，消费者按 `event_id` 幂等处理。Kafka 未确认的消息保留在本地队列，恢复后补发。进程可能在 Broker 确认后、更新本地状态前退出，消费者仍须去重。生产者在有新确认时清理七天前的已发送记录。断网积压占用状态卷空间，运维需对磁盘与导出日志设告警。本地磁盘不可写时，Cowrie 通过保留读取水位重试。Web、模拟 AI、MySQL 继续响应业务并记录本地审计写入失败。

#### 靶场 `swarm.events` 接入

靶场批准使用 Kafka 明文监听时，在上述专用目录放置下列 `client.json`，并将地址换成已确认的 Broker。采集器还需能访问 Broker 广告出来的分区领导者地址。启用前核对安全组或防火墙允许采集器访问对应监听端口。

```json
{
  "bootstrap.servers": "kafka.lab.example:94",
  "security.protocol": "PLAINTEXT",
  "acks": "all",
  "enable.idempotence": true,
  "linger.ms": 50,
  "compression.type": "lz4"
}
```

在 `deploy/docker/.env` 中加入以下配置，再执行上面的 Kafka Compose 启动命令。明文模式的生产者 ID 默认是 `swarm-<容器主机名>`，也可在 `client.json` 指定固定的 `client.id`。

```dotenv
HONEYNET_KAFKA_CONFIG_DIR=/etc/honeynet/kafka
HONEYNET_KAFKA_TOPIC=swarm.events
HONEYNET_KAFKA_ALLOW_PLAINTEXT=1
```

明文模式需要采集器开关为 `1`、客户端协议为 `PLAINTEXT` 两项同时满足。共享 Topic 中的蜜网消息继续使用统一事件 JSON，消费者可按 `schema_version`、`entry` 和 `what.kind` 路由，再按 `event_id` 去重。先用获批测试 Topic 核对消费端能处理蜜网事件，再切到共用 Topic。

### 预置蜜饵

基础 Compose 默认开启 `RESEARCH_PRESET_DECOYS=1`。访客在短时间内连续查看 Web 知识库、资产或数据库目录时，界面会提供当前会话可见的相关资料。在 SSH 连续查看配置或日志后，同一模拟终端可看到 `/etc/maintenance-reference.conf` 或 `/var/log/maintenance-reference.log`。预置文件和网页内容使用会话对应的 DWS 事实，并在该次投放期间保持稳定。

访客查看预置内容后继续探索，且自动适配已启用时，系统才将有明确后续行为的会话交给 AI。Web 的在线生成依赖已有可适配场景。SSH 调用使用已投放文件的 DWS 版本，生成结果经现有发布校验后作为新文件提供。模型不可用时预置投放仍可用。Dashboard 的「部署与运行」显示最近 24 小时的投放、读取、继续探索、AI 排队和平均投放耗时。

### 独立 HTTP 蜜罐预热池

需要在预置资料中提供独立的 HTTP 复核服务时，追加本地实例池配置。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml -f deploy/docker/compose.warm-http.yaml up --build --wait
```

两个实例启动时已预热。访客先打开自己的预置资料，再点击「查看复核查询服务」时才按会话分配实例，租约最多 120 秒。查询服务使用同一份资料和同一 DWS 版本。池满时返回原资料。单个实例请求失败时，网关返回原资料并短暂隔离故障实例。已确认就绪的空闲实例会重新参与分配。

实例位于独立的内部网络，不发布宿主机端口。入口网关验证素材与会话的归属关系，各实例只接收本次请求所需的只读投影，保留各自的健康戳。Dashboard 的「部署与运行」展示可分配、已租用、回退和失败记录。此配置适用于单机 Docker Compose 的 HTTP 池。

### MySQL 预置复核表和预热容器

开启预置投放后，使用已有的合成目录账号，在**同一条 MySQL 连接**上查看库目录、查看表清单，再查询复核表。

```sql
SELECT name, engine FROM collab_core.catalog;
SHOW TABLES FROM collab_core;
SELECT subject, note, world_version FROM collab_core.reference_maintenance;
```

首两种查询触发预置复核表。客户端可以立即读取固定到该连接 DWS 版本的记录。读完再执行目录或表清单查询，且自动生成已启用时，才为该连接排队一次 AI 任务。通过 DWS 校验并发布的内容作为同一表的后续记录提供。

通过附加配置启动两个预热工作容器，复核表首次被读取时才租用空闲容器。租约最长 120 秒，断开连接时会主动释放。池满、工作容器退出或请求超过约 800 毫秒时，MySQL 入口返回同一份预置记录。工作容器没有网络，只挂自己的投影目录。客户端始终连接现有的 MySQL 入口。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml -f deploy/docker/compose.warm-mysql.yaml up --build --wait
```

可同时追加 `-f deploy/docker/compose.warm-http.yaml` 开启 HTTP 实例池。Dashboard 的「部署与运行」分别显示两种池的就绪数、占用数和回退数，MySQL 面板还显示工作容器实际完成的复核查询次数。

## 3. 验收

1. 用浏览器打开访客首页和 Dashboard，并确认 Dashboard 会要求登录。
2. 检查 Cowrie 的 SSH 握手、模拟 MySQL 的目录查询以及模拟 AI API 的模型列表和对话响应。
3. 在 Dashboard 激活一个经过校验的候选场景，确认 DWS 发布完成，访客网关能返回场景内容。
4. 用同一访客地址请求 `/api/research/status` 和 `/api/evidence/runs`，两个请求均应返回 404。

本配置的默认端口只能从宿主机访问。正式开放访客端口前，按目标环境复验管理网隔离、Docker 出站策略、SELinux 和真实模型连通性。

本次在 Linux 虚拟环境中启动了基础 Compose。实测通过 Web 与模拟 AI API 交互、Cowrie SSH 握手、MySQL 目录查询，以及 Dashboard 鉴权和访客入口隔离。用确定性模型生成候选场景，实测通过 DWS 发布和模拟接口访问。MySQL 停止时，依赖该服务的新场景被拒绝激活。已激活场景所依赖的 MySQL 停止后，控制面自动恢复上一场景。

## 双机联调

双机配置用于验证独立存储、发布回滚和事件回传。OPS 主机运行 Dashboard、控制面和 DWS 主库，蜜罐主机运行 Web、模拟 AI、MySQL、Cowrie 和私网同步服务。两台机器各有本地状态卷。OPS 主动连接蜜罐机的 `8444/TCP`，同步链路使用双向 TLS。现有单机启动命令适用于完整功能回归。

### 主机与证书

- OPS 主机只允许从堡垒机或运维网访问 SSH。Dashboard 经 SSH 隧道访问，控制 API 在 Compose 管理网内提供。OPS 出向允许访问蜜罐机私网端口和配置的模型网关。
- 蜜罐主机将 `8444/TCP` 绑定至私网地址，云安全组与宿主机防火墙仅允许 OPS 私网来源访问该端口。访客入口按靶场开放范围配置。若启用 Kafka，另外允许日志导出器访问 Broker。
- 为同步专门签发两套证书。OPS 证书目录放 `ca.pem`、`client.pem`、`client.key`。蜜罐主机证书目录放 `client-ca.pem`、`server.pem`、`server.key`。服务证书的 SAN 要与 OPS 配置的私网域名或 IP 一致，客户端和服务端证书分别具有 `clientAuth` 与 `serverAuth` 用途。私钥放在仓库外，权限授予对应容器 UID 10001。两套签发 CA 的私钥留在签发端。
- 每台机器仅保存本机的环境文件。OPS 环境文件填写 `HONEYNET_SPLIT_ENDPOINT=https://<蜜罐机私网域名或IP>:8444`、`HONEYNET_SPLIT_CLIENT_TLS_DIR`、`HONEYNET_CONTROL_TOKEN`、`HONEYNET_DASHBOARD_PASSWORD` 和模型配置。蜜罐环境文件填写 `HONEYNET_SPLIT_PRIVATE_BIND`、`HONEYNET_SPLIT_SERVER_TLS_DIR`、`HONEYNET_PUBLIC_BIND` 和一组专用的 `HONEYNET_MYSQL_PASSWORD` 合成凭据。

### 分开启动

在蜜罐机使用独立的环境文件启动。

```bash
docker compose -p honeynet-decoy --env-file /etc/honeynet/decoy.env \
  -f deploy/docker/compose.split-decoy.yaml up -d --build --wait
```

Kafka 仍从蜜罐机的本地持久队列推送。需要同时联调 Kafka 时，在蜜罐机的命令上追加 `-f deploy/docker/compose.kafka.yaml`，其环境文件按本文的 Kafka 段落配置。

在 OPS 主机启动控制面。

```bash
docker compose -p honeynet-ops --env-file /etc/honeynet/ops.env \
  -f deploy/docker/compose.split-ops.yaml up -d --build --wait
```

OPS 发布场景时，蜜罐机检查准备情况，OPS 收到切换回执后更新本地激活记录。同步中断后可以继续访问已发布场景，蜜罐机继续缓存事件，连接恢复后按顺序补拉。Dashboard 的「部署与运行 → 蜜罐主机事件」展示已回传数据。当前同步队列保留事件，联调期间监控磁盘空间。必须保留蜜罐主机的事件队列卷及其流标识，使用空卷替换时 OPS 会拒绝接续原游标。

### 启用自动生成与其他服务

在两台机器各自的环境文件中设置 `RESEARCH_AUTOMATIC_DECOYS=1`。模型地址、模型名和模型密钥只填在 OPS 环境文件。私网同步通道上传有限的行为分类和场景引用，OPS 完成模型调用与 DWS 校验，再把生成结果送回原访客会话。Dashboard 的「场景发布」处理激活和回滚，「会话证据」显示生成结果，「证据处置」需要运营账号提交、审核账号批准。

OPS 的已审批公开知识文档和数据库目录图自动同步到蜜罐机。审批私有图后，在「场景发布」给对应场景签发版本票据，选择使用方入口。蜜罐主机使用本地版本映射保留已有会话的视图。公开投影和 Cowrie 的终端目录从同一个蜜罐本地持久化点提交。

需要合成员工时，在蜜罐机命令上追加 `-f deploy/docker/compose.employees.yaml --profile employees`，并配置该文件所需的合成凭据和已验证的 Cowrie 主机公钥。需要预热池时，追加 `-f deploy/docker/compose.split-warm.yaml`，启用 `--profile warm-http` 或 `--profile warm-mysql`，同时将对应的 `HONEYNET_WARM_HTTP` 或 `HONEYNET_WARM_MYSQL` 设为 1。

### L3 独立实例

L3 仅在专门配置了主机运行器的蜜罐机上启用。运行器所在的账户使用专用 rootless Docker daemon，预先拉取配置中指定的固定摘要 Nginx 或 MySQL 镜像。运行器只提供 Unix socket，L3 实例使用 Docker 的 `network=none`，由蜜罐侧检查协议是否就绪。Docker 管理接口仅授权给主机运行器。

从与 Compose 相同的仓库版本使用 Python 3.12 安装依赖，用蜜罐主机的专用运行账户启动运行器。将 `HONEYNET_L3_STATE_DIR` 指向长度较短的私有目录，给 `HONEYNET_L3_HTTP_IMAGE` 和 `HONEYNET_L3_MYSQL_IMAGE` 填写已批准的镜像摘要。控制 socket 放在独立目录并只授权运行器与私网同步服务访问。

```bash
python -m uvicorn research.split_runtime:app \
  --uds /run/honeynet-l3/runtime.sock --no-proxy-headers --no-access-log
```

在蜜罐环境文件设置 `HONEYNET_SPLIT_RUNTIME_DIR=/run/honeynet-l3`，再给蜜罐的 Compose 启动命令追加 `-f deploy/docker/compose.split-runtime.yaml`。在 Dashboard 单独审批需要 L3 的场景，或在 OPS 环境按需设置 `RESEARCH_AUTO_SERVICE_CAPABILITIES`。控制面在蜜罐机完成启动和协议检查后才切换场景。

### 成对备份与恢复

停写后分别备份两台主机。OPS 备份其 `/state/runtime`。蜜罐端同时备份 `/state/runtime`、`/state/cowrie/world.sqlite`、`/state/split/events.sqlite` 以及启用时的 Kafka 队列。TLS 私钥、模型密钥和运维配置另由受控配置存储恢复。以下命令可通过各自 Compose 的 `tools backup` 容器执行，或在能访问这些路径的部署环境运行。

```bash
# OPS
python -m deploy.state_backup snapshot --state /state/runtime --destination /backup/ops

# 蜜罐机。启用 Kafka 时额外传入 --kafka-spool /state/kafka/events.sqlite
python -m deploy.state_backup snapshot --state /state/runtime \
  --cowrie /state/cowrie/world.sqlite --split-spool /state/split/events.sqlite \
  --destination /backup/decoy

# 在能同时读取两份备份的运维环境校验配对
python -m deploy.state_backup verify-pair --ops /backup/ops --decoy /backup/decoy
python -m deploy.state_backup restore --bundle /backup/ops --destination /restore/ops
python -m deploy.state_backup restore --bundle /backup/decoy --destination /restore/decoy
```

将各自的 `state` 目录恢复到对应主机的 `/state/runtime`，蜜罐端将 `cowrie`、`split` 和已备份的 `kafka` 放回各自子目录。业务状态备份包含 Cowrie 桥接游标。保留独立的 Cowrie 原始日志卷，以便原文件标识和游标匹配。恢复后检查发布版本、OPS 回传游标和目标 Kafka Broker 连通性。正式上线还需在目标 Rocky Linux 9 CVM 上执行安全组与备份恢复验证。
