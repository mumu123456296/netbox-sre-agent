# NetBox SRE AI Agent

**基于 NetBox + Docker + DeepSeek Tool Calling 的智能运维自动化平台**


## 1. 项目介绍

NetBox SRE AI Agent 是一个面向 SRE / DevOps 场景的智能运维自动化项目。

项目以 NetBox Docker 部署环境作为监控和分析对象，使用 Python、FastAPI、Docker SDK、NetBox REST API 和 DeepSeek 大模型构建具备 Tool Calling 能力的 AI Agent。

当 NetBox 服务发生异常时，Agent 可以自动获取服务状态、容器运行状态和容器日志，调用 DeepSeek 进行故障分析，生成诊断报告，并将处置建议提交给管理员审批。

管理员批准后，Agent 才执行对应的运维操作，并在操作完成后进行恢复验证，最终将执行过程写入 SQLite 审计记录。

项目实现了从故障发现、信息采集、AI 分析、人工审批、自动执行到恢复验证的运维闭环。

## 2. 项目设计目标

- 将 AI 大模型应用于实际 SRE / DevOps 运维场景。
- 实现真正的 Function Calling / Tool Calling，而不只是将问题发送给大模型。
- 通过工具调用获取真实的 NetBox 和 Docker 环境数据。
- 将 AI 诊断与实际运维操作分离。
- 引入管理员审批，避免 AI 未经授权直接执行高风险操作。
- 通过审计记录实现运维操作追踪。

## 3. 系统架构

```text
                  Administrator
                        |
                        v
               Web Management UI
                        |
                        v
                 FastAPI Backend
                        |
          +-------------+-------------+
          |             |             |
          v             v             v
     NetBox API     Docker SDK    SQLite DB
          |             |             |
          v             v             v
      NetBox       Docker Engine   Audit Records
          |
          |
          v
    Monitoring Engine
          |
          v
    Failure Detection
          |
          v
     AI Agent Engine
          |
          v
     DeepSeek API
          |
          v
      Tool Calling
          |
    +-----+------------------+
    |                        |
    v                        v
NetBox Status          Container Status
    |                        |
    +------------+-----------+
                 |
                 v
           AI Diagnosis
                 |
                 v
          Approval Request
                 |
                 v
         Administrator Review
                 |
           +-----+-----+
           |           |
           v           v
         Reject      Approve
                       |
                       v
                Docker Operation
                       |
                       v
                Recovery Check
                       |
                       v
                 Audit Logging
```

## 4. 核心功能

### 4.1 NetBox 健康监控

通过 NetBox REST API 定期检测服务状态。

监控内容：

- NetBox API 是否可访问。
- HTTP 响应状态码。
- NetBox 版本信息。
- API 健康状态。

支持定时监控和异常检测。

### 4.2 Docker 容器监控

通过 Docker SDK 和 Docker Socket 获取容器运行信息。

监控内容：

- 容器名称。
- 容器运行状态。
- 容器健康状态。
- 容器重启次数。
- 容器运行日志。

### 4.3 DeepSeek AI 故障诊断

使用 DeepSeek API 进行故障分析。

Agent 将采集到的真实环境信息提供给模型，由模型分析故障原因并提出处置建议。

诊断内容包括：

- 故障现象。
- 可能原因。
- 影响范围。
- 建议排查步骤。
- 推荐处置措施。

### 4.4 Tool Calling 工具调用

Agent 为大模型提供受控的工具调用接口。

当前设计的只读工具包括：

| 工具名称 | 功能 |
|---|---|
| get_netbox_status | 获取 NetBox API 状态 |
| get_container_status | 获取 Docker 容器状态 |
| get_container_logs | 获取容器日志 |

模型根据故障分析需要选择工具，由 Agent 执行工具并将真实结果返回给模型。

工具执行流程：

1. Agent 向 DeepSeek 发送用户问题和工具定义。
2. DeepSeek 根据任务决定是否调用工具。
3. Agent 解析模型返回的 Tool Call。
4. Agent 执行对应的本地工具函数。
5. 将工具执行结果返回给模型。
6. 模型结合工具结果生成诊断报告。

**重要：模型只负责分析和提出建议，不直接获得 Docker 操作权限。**

### 4.5 管理员审批

对于容器重启等具有影响性的操作，必须经过管理员审批。

审批内容包括：

- 故障诊断结果。
- 建议执行的操作。
- 操作目标容器。
- 审批状态。
- 审批人。
- 审批时间。
- 审批有效期。

审批过期后不允许执行。

### 4.6 自动恢复与验证

管理员批准后，Agent 才通过 Docker SDK 执行授权的容器操作。

执行后再次检测 NetBox API 和容器状态，判断服务是否恢复。

恢复验证结果写入审计记录。

### 4.7 SQLite 审计记录

通过 SQLite 保存诊断、审批和执行过程。

记录内容包括：

- 故障事件。
- AI 诊断结果。
- 管理员审批记录。
- 实际执行动作。
- 执行开始和结束时间。
- 恢复验证结果。
- 操作审计信息。

### 4.8 Web 运维管理页面

通过 FastAPI 提供后端 API，使用 Web 页面展示 Agent 的运行情况。

页面功能：

- NetBox 健康状态。
- Docker 容器运行状态。
- DeepSeek 诊断报告。
- 待审批任务。
- 审批通过和拒绝。
- 自动恢复结果。
- 历史审计记录。

## 5. 自动化运维闭环

项目的核心工作流程如下：

```text
1. 定时监控 NetBox
        |
        v
2. 检测服务是否异常
        |
        v
3. 连续失败达到阈值
        |
        v
4. 采集 NetBox 和 Docker 信息
        |
        v
5. DeepSeek Tool Calling
        |
        v
6. AI 分析故障原因
        |
        v
7. 生成诊断报告和处置建议
        |
        v
8. 创建管理员审批任务
        |
        v
9. 管理员批准或拒绝
        |
        v
10. 执行授权的运维操作
        |
        v
11. 检查服务恢复情况
        |
        v
12. 保存审计记录
```

默认监控参数设计：

| 参数 | 示例值 |
|---|---|
| 监控间隔 | 60 秒 |
| 连续失败阈值 | 3 次 |
| 审批有效期 | 30 分钟 |
| 恢复验证时间 | 最长 60 秒 |

具体参数以实际环境配置为准。

## 6. 技术栈

| 技术 | 用途 |
|---|---|
| Python | Agent 核心开发 |
| FastAPI | 后端 API |
| Uvicorn | ASGI 服务 |
| Docker Compose | 容器编排 |
| Docker SDK | Docker 容器管理 |
| NetBox REST API | 获取 NetBox 状态 |
| DeepSeek API | AI 故障诊断 |
| Tool Calling | 大模型工具调用 |
| SQLite | 诊断、审批和审计存储 |
| HTML / CSS / JavaScript | Web 管理界面 |

## 7. 项目目录

以下为项目结构示例，实际文件以仓库代码为准。

```text
netbox-sre-agent/
├── app/
│   ├── main.py
│   ├── agent.py
│   ├── config.py
│   └── static/
│       └── index.html
├── data/
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```

## 8. 部署方式

### 8.1 环境要求

- Linux 服务器。
- Docker Engine。
- Docker Compose Plugin。
- 已部署并正常运行的 NetBox Docker 环境。
- 可访问 DeepSeek API 的网络环境。

### 8.2 获取项目

```bash
git clone https://github.com/你的GitHub用户名/netbox-sre-agent.git

cd netbox-sre-agent
```

### 8.3 配置环境变量

```bash
cp .env.example .env
vi .env
```

根据实际环境配置：

- NETBOX_URL
- NETBOX_API_TOKEN
- DEEPSEEK_API_KEY
- Docker 容器名称
- 管理员 Token

不要将真实密钥提交到 GitHub。

### 8.4 启动 Agent

```bash
docker compose up -d --build
```

查看容器：

```bash
docker compose ps
```

查看日志：

```bash
docker compose logs -f agent
```

### 8.5 访问 Web 管理页面

假设 Agent 对外端口为 8090：

```text
http://服务器IP:8090
```

### 8.6 检查健康状态

```bash
curl http://127.0.0.1:8090/healthz
```

检查 Dashboard：

```bash
curl http://127.0.0.1:8090/api/web/dashboard
```

具体 API 路径和返回字段以实际代码为准。

## 9. 安全设计

项目采用 AI 分析与运维执行分离的设计。

- AI 只能调用授权的只读工具。
- 不向模型暴露 Docker Socket。
- 高风险操作必须经过管理员审批。
- 审批任务设置有效期。
- 执行前检查审批状态和有效性。
- 使用 SQLite 记录操作审计。
- 管理员接口使用独立认证信息。
- 通过环境变量管理 API 密钥。
- Docker Socket 应仅向 Agent 授予必要的访问权限。

注意：Docker Socket 通常具有较高宿主机控制权限，因此需要严格限制 Agent 的网络访问、接口权限和操作范围。

## 10. 演示流程

建议演示以下场景：

1. 打开 Web 管理页面，查看 NetBox 健康状态。
2. 查看 Docker 容器运行状态。
3. 通过故障模拟展示异常检测。
4. 展示 Agent 调用 DeepSeek Tool Calling。
5. 展示 AI 生成的故障诊断报告。
6. 展示待审批任务。
7. 管理员批准操作。
8. 展示容器操作执行结果。
9. 展示 NetBox 恢复验证。
10. 查看 SQLite 历史审计记录。

演示时应使用测试环境，避免直接对生产 NetBox 服务进行故障模拟。

## 11. 后续规划

- 增加更多 NetBox 资源检查工具。
- 增加 PostgreSQL 和 Redis 健康检测。
- 增加 Docker 容器资源监控。
- 增加多故障事件关联分析。
- 增加 Prometheus 指标采集。
- 增加告警通知机制。
- 增加多角色审批和权限管理。
- 增加更多经过审批的自动化处置动作。

## 12. 项目价值

本项目不仅实现了大模型问答，而是将大模型与真实运维环境结合：

- 通过 Tool Calling 获取真实系统数据。
- 通过 AI 分析辅助故障定位。
- 通过审批机制控制高风险操作。
- 通过 Docker SDK 执行实际运维动作。
- 通过恢复验证确认处置结果。
- 通过审计记录追踪完整执行过程。

项目体现了 AI Agent 在 SRE / DevOps 自动化运维中的实际应用。

## 13. License

本项目可根据实际发布情况选择 MIT License 或其他开源协议。

