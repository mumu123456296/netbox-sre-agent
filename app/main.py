import os
import json
import time
import uuid
import hmac
import sqlite3
import logging
import threading
from pathlib import Path
from fastapi.responses import FileResponse
#from datetime import datetime, timezone
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager

import requests
import docker
from fastapi import FastAPI, Header, HTTPException
from openai import OpenAI

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("netbox-agent")

# =========================
# 配置
# =========================

NETBOX_URL = os.getenv("NETBOX_URL", "").rstrip("/")
NETBOX_API_TOKEN = os.getenv("NETBOX_API_TOKEN", "")
NETBOX_CONTAINER_NAME = os.getenv("NETBOX_CONTAINER_NAME", "")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv(
    "DEEPSEEK_BASE_URL", "https://api.deepseek.com"
)
DEEPSEEK_MODEL = os.getenv(
    "DEEPSEEK_MODEL", "deepseek-flash"
)

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "60"))
FAILURE_THRESHOLD = int(os.getenv("FAILURE_THRESHOLD", "3"))
LOG_TAIL = int(os.getenv("DOCKER_LOG_TAIL", "120"))

ADMIN_TOKEN = os.getenv("SRE_ADMIN_TOKEN", "")
DB_PATH = os.getenv("DATABASE_PATH", "/data/agent.db")


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"



docker_client = docker.from_env()

llm = (
    OpenAI(
        api_key=DEEPSEEK_API_KEY,
        base_url=DEEPSEEK_BASE_URL
    )
    if DEEPSEEK_API_KEY else None
)

stop_event = threading.Event()

state = {
    "failure_count": 0,
    "last_check": None,
    "last_result": None,
    "incident_active": False
}

#增加数据转换函数
def parse_json_value(value):
    if not value:
        return None

    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def diagnostic_to_dict(row):
    return {
        "id": row[0],
        "created_at": row[1],
        "diagnosis": row[2],
        "tool_trace": parse_json_value(row[3]),
        "status": row[4]
    }


def approval_to_dict(row):
    return {
        "id": row[0],
        "diagnostic_id": row[1],
        "created_at": row[2],
        "status": row[3],
        "result": parse_json_value(row[4]),
        "approver": row[5],
        "approved_at": row[6],
        "expires_at": row[7],
        "started_at": row[8],
        "finished_at": row[9],
        "recovery_ok": (
            bool(row[10]) if row[10] is not None else None
        ),
        "action": row[11]
    }


def audit_to_dict(row):
    return {
        "id": row[0],
        "approval_id": row[1],
        "diagnostic_id": row[2],
        "operator": row[3],
        "action": row[4],
        "created_at": row[5],
        "result": parse_json_value(row[6])
    }


#增加 Docker 容器状态查询
def get_netbox_container_status():
    try:
        container = docker_client.containers.get(
            NETBOX_CONTAINER_NAME
        )

        container.reload()

        attrs = container.attrs
        state_info = attrs.get("State", {})

        health = state_info.get(
            "Health", {}
        ).get("Status", "not-configured")

        return {
            "ok": container.status == "running",
            "name": container.name,
            "status": container.status,
            "health": health,
            "started_at": state_info.get("StartedAt"),
            "finished_at": state_info.get("FinishedAt"),
            "restart_count": attrs.get("RestartCount", 0)
        }

    except Exception as exc:
        log.exception("获取 NetBox 容器状态失败")

        return {
            "ok": False,
            "name": NETBOX_CONTAINER_NAME,
            "status": "unknown",
            "health": "unknown",
            "error": str(exc)
        }




def now():
    return datetime.now(timezone.utc).astimezone().isoformat()


# =========================
# 数据库
# =========================

def connect_db():
    return sqlite3.connect(DB_PATH)


#def init_db():
#    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
#
#    with connect_db() as conn:
#        conn.execute("""
#        CREATE TABLE IF NOT EXISTS diagnostics (
#            id TEXT PRIMARY KEY,
#            created_at TEXT,
#            diagnosis TEXT,
#            tool_trace TEXT,
#            status TEXT
#        )
#        """)
#
#        conn.execute("""
#        CREATE TABLE IF NOT EXISTS approvals (
#            id TEXT PRIMARY KEY,
#            diagnostic_id TEXT,
#            created_at TEXT,
#            status TEXT,
#            result TEXT
#        )
#        """)



def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    with connect_db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS diagnostics (
            id TEXT PRIMARY KEY,
            created_at TEXT,
            diagnosis TEXT,
            tool_trace TEXT,
            status TEXT
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS approvals (
            id TEXT PRIMARY KEY,
            diagnostic_id TEXT,
            created_at TEXT,
            status TEXT,
            result TEXT
        )
        """)

        # 为已有 approvals 表增加字段
        columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(approvals)"
            ).fetchall()
        }

        migrations = {
            "approver": "TEXT",
            "approved_at": "TEXT",
            "expires_at": "TEXT",
            "started_at": "TEXT",
            "finished_at": "TEXT",
            "recovery_ok": "INTEGER",
            "action": "TEXT"
        }

        for name, field_type in migrations.items():
            if name not in columns:
                conn.execute(
                    f"ALTER TABLE approvals ADD COLUMN {name} {field_type}"
                )

        # 操作审计表
        conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            approval_id TEXT,
            diagnostic_id TEXT,
            operator TEXT,
            action TEXT,
            created_at TEXT,
            result TEXT
        )
        """)

        # 给历史待审批记录补充有效期
        expiry = (
            datetime.now(timezone.utc)
            + timedelta(minutes=30)
        ).isoformat()

        conn.execute("""
        UPDATE approvals
        SET expires_at=?
        WHERE expires_at IS NULL
          AND status='pending'
        """, (expiry,))




# =========================
# NetBox API 检测
# =========================

def check_netbox():

    headers = {
        "Authorization": f"Bearer {NETBOX_API_TOKEN}",
        "Accept": "application/json"
    }

    try:
        response = requests.get(
            f"{NETBOX_URL}/api/status/",
            headers=headers,
            timeout=8
        )

        response.raise_for_status()

        return {
            "ok": True,
            "http_status": response.status_code,
            "data": response.json()
        }

    except Exception as exc:

        return {
            "ok": False,
            "error": str(exc)
        }


# =========================
# Docker 容器检测
# =========================

def get_container_status():

    try:
        container = docker_client.containers.get(
            NETBOX_CONTAINER_NAME
        )

        container.reload()

        return {
            "ok": True,
            "name": container.name,
            "status": container.status,
            "restart_count": container.attrs.get(
                "RestartCount", 0
            ),
            "health": container.attrs.get(
                "State", {}
            ).get("Health", {}).get(
                "Status", "not-configured"
            )
        }

    except Exception as exc:

        return {
            "ok": False,
            "error": str(exc)
        }


# =========================
# Docker 日志
# =========================

def get_container_logs():

    try:
        container = docker_client.containers.get(
            NETBOX_CONTAINER_NAME
        )

        logs = container.logs(
            tail=LOG_TAIL,
            timestamps=True
        ).decode("utf-8", errors="replace")

        return {
            "ok": True,
            "logs": logs[-16000:]
        }

    except Exception as exc:

        return {
            "ok": False,
            "error": str(exc)
        }


# =========================
# Tool Calling 工具定义
# =========================

TOOLS = [

    {
        "type": "function",
        "function": {
            "name": "get_netbox_status",
            "description": "检测 NetBox API 健康状态",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    },

    {
        "type": "function",
        "function": {
            "name": "get_container_status",
            "description": "获取 NetBox Docker 容器状态",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    },

    {
        "type": "function",
        "function": {
            "name": "get_container_logs",
            "description": "获取 NetBox 容器最近日志",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    }
]


# =========================
# 本地工具执行器
# =========================

def execute_tool(name):

    if name == "get_netbox_status":
        return check_netbox()

    if name == "get_container_status":
        return get_container_status()

    if name == "get_container_logs":
        return get_container_logs()

    return {"error": "工具不存在"}


# =========================
# DeepSeek Agent
# =========================

def diagnose(status):

    if not llm:
        return "未配置 DeepSeek API Key，无法进行 AI 诊断。", []

    messages = [

        {
            "role": "system",
            "content": """
你是一个专业的 SRE 运维诊断 Agent。

你可以调用工具：
1. 查询 NetBox API 状态
2. 查询 Docker 容器状态
3. 查询 Docker 容器日志

请根据真实工具返回结果分析故障。

输出：
1. 故障现象
2. 故障原因
3. 日志证据
4. 处理建议
5. 是否建议重启
6. 重启风险

严禁直接执行重启。
所有重启操作必须由管理员审批。
请使用中文回答。
"""
        },

        {
            "role": "user",
            "content": json.dumps(
                status,
                ensure_ascii=False
            )
        }
    ]

    trace = []

    for _ in range(5):

        response = llm.chat.completions.create(
            model=DEEPSEEK_MODEL,
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            temperature=0.2,
            extra_body={
                "thinking": {"type": "disabled"}
            }
        )

        msg = response.choices[0].message

        if not msg.tool_calls:
            return msg.content or "没有生成诊断结果", trace

        messages.append(
            msg.model_dump(exclude_none=True)
        )

        for call in msg.tool_calls:

            result = execute_tool(
                call.function.name
            )

            trace.append({
                "tool": call.function.name,
                "result": result
            })

            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(
                    result,
                    ensure_ascii=False
                )
            })

    return "达到最大工具调用次数，请人工检查。", trace


# =========================
# 创建诊断和审批记录
# =========================


def create_diagnostic(status):

    diagnostic_id = str(uuid.uuid4())
    approval_id = str(uuid.uuid4())

    diagnosis, trace = diagnose(status)

    created_at = now()

    expires_at = (
        datetime.now(timezone.utc)
        + timedelta(minutes=30)
    ).isoformat()

    with connect_db() as conn:

        conn.execute(
            """
            INSERT INTO diagnostics
            (id, created_at, diagnosis, tool_trace, status)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                diagnostic_id,
                created_at,
                diagnosis,
                json.dumps(trace, ensure_ascii=False),
                "pending"
            )
        )

        conn.execute(
            """
            INSERT INTO approvals
            (id, diagnostic_id, created_at, status,
             result, expires_at, action)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                diagnostic_id,
                created_at,
                "pending",
                None,
                expires_at,
                "restart_netbox"
            )
        )

    log.warning(
        "诊断完成 diagnostic_id=%s approval_id=%s",
        diagnostic_id,
        approval_id
    )

    return {
        "diagnostic_id": diagnostic_id,
        "approval_id": approval_id,
        "diagnosis": diagnosis,
        "expires_at": expires_at
    }



# =========================
# 定时监控
# =========================

def monitor_loop():

    while not stop_event.is_set():

        result = check_netbox()

        state["last_check"] = now()
        state["last_result"] = result

        if result["ok"]:

            state["failure_count"] = 0
            state["incident_active"] = False

            log.info("NetBox API 已恢复正常")

        else:

            state["failure_count"] += 1

            log.error(
                "NetBox 检测失败，连续次数：%s",
                state["failure_count"]
            )

            if (
                state["failure_count"] >= FAILURE_THRESHOLD
                and not state["incident_active"]
            ):

                # 先锁定当前故障事件，避免重复创建
                state["incident_active"] = True

                try:

                    create_diagnostic(result)

                    log.warning(
                        "故障诊断及审批记录已生成"
                    )

                except Exception:

                    # 诊断失败，允许后续重试
                    state["incident_active"] = False

                    log.exception("AI 诊断失败")

        stop_event.wait(CHECK_INTERVAL)

# =========================
# 管理认证
# =========================

def require_admin(token):

    if (
        not ADMIN_TOKEN
        or not token
        or not hmac.compare_digest(token, ADMIN_TOKEN)
    ):
        raise HTTPException(
            status_code=401,
            detail="管理员认证失败"
        )


# =========================
# FastAPI
# =========================

@asynccontextmanager
async def lifespan(app):

    init_db()

    thread = threading.Thread(
        target=monitor_loop,
        daemon=True
    )

    thread.start()

    yield

    stop_event.set()
    thread.join(timeout=3)


app = FastAPI(
    title="NetBox SRE Agent",
    lifespan=lifespan
)


@app.get("/healthz")
def healthz():

    return {
        "status": "running",
        "time": now()
    }


@app.get("/api/status")
def api_status(
    x_admin_token: str = Header(None)
):

    require_admin(x_admin_token)

    return {
        **state,
        "container": get_container_status()
    }


@app.get("/api/diagnostics")
def diagnostics(
    x_admin_token: str = Header(None)
):

    require_admin(x_admin_token)

    with connect_db() as conn:

        rows = conn.execute(
            "SELECT * FROM diagnostics ORDER BY created_at DESC"
        ).fetchall()

    return rows


@app.get("/api/approvals")
def approvals(
    x_admin_token: str = Header(None)
):

    require_admin(x_admin_token)

    with connect_db() as conn:

        rows = conn.execute(
            "SELECT * FROM approvals ORDER BY created_at DESC"
        ).fetchall()

    return rows


# =========================
# 人工审批后执行重启
# =========================


@app.post("/api/approvals/{approval_id}/approve")
def approve(
    approval_id: str,
    x_admin_token: str = Header(None),
    x_admin_name: str = Header("unknown")
):

    require_admin(x_admin_token)

    operator = x_admin_name.strip()

    if not operator or operator == "unknown":
        raise HTTPException(
            status_code=400,
            detail="必须提供 X-Admin-Name"
        )

    # 第一步：使用 SQLite 写事务锁定审批单
    expired = False

    with connect_db() as conn:

        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute(
            """
            SELECT id, diagnostic_id, status, expires_at
            FROM approvals
            WHERE id=?
            """,
            (approval_id,)
        ).fetchone()

        if not row:
            raise HTTPException(
                status_code=404,
                detail="审批记录不存在"
            )

        if row[2] != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"审批状态不允许执行: {row[2]}"
            )

        expires_at = row[3]

        if expires_at:
            expiry = datetime.fromisoformat(expires_at)

            if expiry <= datetime.now(timezone.utc):
                conn.execute(
                    """
                    UPDATE approvals
                    SET status='expired',
                        approver=?,
                        finished_at=?
                    WHERE id=?
                    """,
                    (operator, now(), approval_id)
                )

                expired = True

        if not expired:

            cursor = conn.execute(
                """
                UPDATE approvals
                SET status='executing',
                    approver=?,
                    approved_at=?,
                    started_at=?
                WHERE id=? AND status='pending'
                """,
                (
                    operator,
                    now(),
                    now(),
                    approval_id
                )
            )

            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="审批单已被其他请求处理"
                )

    if expired:
        raise HTTPException(
            status_code=410,
            detail="审批单已过期"
        )

    diagnostic_id = row[1]

    # 第二步：执行指定容器恢复
    try:

        container = docker_client.containers.get(
            NETBOX_CONTAINER_NAME
        )

        # 只操作配置指定的 NetBox 容器
        if container.name != NETBOX_CONTAINER_NAME:
            raise RuntimeError("容器名称校验失败")

        log.warning(
            "管理员 %s 批准重启容器 %s",
            operator,
            container.name
        )

        container.restart(timeout=30)

        # 第三步：自动验证恢复结果
        verification = verify_netbox_recovery()

        success = verification["ok"]

        result = {
            "ok": success,
            "container": NETBOX_CONTAINER_NAME,
            "operator": operator,
            "restart_executed": True,
            "verification": verification,
            "time": now()
        }

        final_status = (
            "executed"
            if success
            else "recovery_failed"
        )

    except Exception as exc:

        log.exception("NetBox 自动恢复执行失败")

        result = {
            "ok": False,
            "container": NETBOX_CONTAINER_NAME,
            "operator": operator,
            "restart_executed": False,
            "error": str(exc),
            "time": now()
        }

        final_status = "failed"

    # 第四步：保存执行结果
    with connect_db() as conn:

        conn.execute(
            """
            UPDATE approvals
            SET status=?,
                result=?,
                recovery_ok=?,
                finished_at=?
            WHERE id=? AND status='executing'
            """,
            (
                final_status,
                json.dumps(result, ensure_ascii=False),
                1 if result["ok"] else 0,
                now(),
                approval_id
            )
        )

        conn.execute(
            """
            UPDATE diagnostics
            SET status=?
            WHERE id=?
            """,
            (final_status, diagnostic_id)
        )

    # 第五步：审计
    record_audit(
        approval_id,
        diagnostic_id,
        operator,
        "restart_netbox",
        result
    )

    return {
        "approval_id": approval_id,
        "status": final_status,
        **result
    }




@app.post("/api/approvals/{approval_id}/reject")
def reject(
    approval_id: str,
    x_admin_token: str = Header(None),
    x_admin_name: str = Header("unknown")
):

    require_admin(x_admin_token)

    operator = x_admin_name.strip()

    if not operator or operator == "unknown":
        raise HTTPException(
            status_code=400,
            detail="必须提供 X-Admin-Name"
        )

    with connect_db() as conn:

        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute(
            """
            SELECT diagnostic_id, status
            FROM approvals
            WHERE id=?
            """,
            (approval_id,)
        ).fetchone()

        if not row:
            raise HTTPException(404, "审批记录不存在")

        if row[1] != "pending":
            raise HTTPException(
                409,
                f"审批状态不允许拒绝: {row[1]}"
            )

        conn.execute(
            """
            UPDATE approvals
            SET status='rejected',
                approver=?,
                finished_at=?
            WHERE id=? AND status='pending'
            """,
            (operator, now(), approval_id)
        )

        conn.execute(
            """
            UPDATE diagnostics
            SET status='rejected'
            WHERE id=?
            """,
            (row[0],)
        )

    result = {
        "ok": True,
        "status": "rejected",
        "operator": operator,
        "time": now()
    }

    record_audit(
        approval_id,
        row[0],
        operator,
        "reject",
        result
    )

    return result


#增加审计记录函数
def record_audit(
    approval_id,
    diagnostic_id,
    operator,
    action,
    result
):
    with connect_db() as conn:
        conn.execute(
            """
            INSERT INTO audit_events
            (approval_id, diagnostic_id, operator,
             action, created_at, result)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                diagnostic_id,
                operator,
                action,
                now(),
                json.dumps(result, ensure_ascii=False)
            )
        )



#增加自动恢复验证函数

def verify_netbox_recovery(max_attempts=12):

    for attempt in range(1, max_attempts + 1):

        try:
            container = docker_client.containers.get(
                NETBOX_CONTAINER_NAME
            )

            container.reload()

            container_status = container.status

            health = container.attrs.get(
                "State", {}
            ).get(
                "Health", {}
            ).get(
                "Status", "not-configured"
            )

            api_result = check_netbox()

            if (
                container_status == "running"
                and health != "unhealthy"
                and api_result["ok"]
            ):
                return {
                    "ok": True,
                    "container_status": container_status,
                    "container_health": health,
                    "api": api_result,
                    "attempt": attempt,
                    "time": now()
                }

        except Exception as exc:

            log.warning(
                "恢复验证第 %s 次失败: %s",
                attempt,
                exc
            )

        if attempt < max_attempts:
            time.sleep(5)

    return {
        "ok": False,
        "error": "60秒内未能确认 NetBox 恢复",
        "time": now()
    }



#增加审计查询接口
@app.get("/api/audit")
def audit(
    x_admin_token: str = Header(None)
):

    require_admin(x_admin_token)

    with connect_db() as conn:

        rows = conn.execute("""
            SELECT
                id,
                approval_id,
                diagnostic_id,
                operator,
                action,
                created_at,
                result
            FROM audit_events
            ORDER BY id DESC
            LIMIT 100
        """).fetchall()

    return [
        {
            "id": row[0],
            "approval_id": row[1],
            "diagnostic_id": row[2],
            "operator": row[3],
            "action": row[4],
            "created_at": row[5],
            "result": json.loads(row[6])
        }
        for row in rows
    ]



@app.get("/", include_in_schema=False)
def web_index():
    return FileResponse(STATIC_DIR / "index.html")





#增加统一 Dashboard API
@app.get("/api/web/dashboard")
def web_dashboard(
    x_admin_token: str = Header(None)
):
    require_admin(x_admin_token)

    # NetBox API 实时状态
    try:
        netbox_status = check_netbox()
    except Exception as exc:
        netbox_status = {
            "ok": False,
            "error": str(exc)
        }

    # Docker 容器状态
    container_status = get_netbox_container_status()

    with connect_db() as conn:

        # 最近 20 条诊断记录
        diagnostic_rows = conn.execute("""
            SELECT
                id,
                created_at,
                diagnosis,
                tool_trace,
                status
            FROM diagnostics
            ORDER BY created_at DESC
            LIMIT 20
        """).fetchall()

        # 最近 50 条审批记录
        approval_rows = conn.execute("""
            SELECT
                id,
                diagnostic_id,
                created_at,
                status,
                result,
                approver,
                approved_at,
                expires_at,
                started_at,
                finished_at,
                recovery_ok,
                action
            FROM approvals
            ORDER BY created_at DESC
            LIMIT 50
        """).fetchall()

        # 最近 100 条审计记录
        audit_rows = conn.execute("""
            SELECT
                id,
                approval_id,
                diagnostic_id,
                operator,
                action,
                created_at,
                result
            FROM audit_events
            ORDER BY id DESC
            LIMIT 100
        """).fetchall()

    diagnostics = [
        diagnostic_to_dict(row)
        for row in diagnostic_rows
    ]

    approvals = [
        approval_to_dict(row)
        for row in approval_rows
    ]

    audits = [
        audit_to_dict(row)
        for row in audit_rows
    ]

    pending_count = sum(
        1 for item in approvals
        if item["status"] == "pending"
    )

    return {
        "success": True,
        "updated_at": now(),

        "summary": {
            "netbox_ok": bool(netbox_status.get("ok")),
            "container_ok": bool(container_status.get("ok")),
            "pending_count": pending_count,
            "diagnostic_count": len(diagnostics)
        },

        "netbox": netbox_status,
        "container": container_status,
        "diagnostics": diagnostics,
        "approvals": approvals,
        "audits": audits
    }
