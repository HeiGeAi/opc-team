# OPC Team - 多平台部署指南

OPC Team 当前默认会初始化一套 21 角色 roster，并按 `daily / important / full` 三档编组运行：

- `daily`：3 个常驻 sub-agent，适合日常问题和短链路决策
- `important`：9 个核心 sub-agent（含红队诤友），适合策略、产品、交付类重要任务
- `full`：21 角色满编协同，适合用户指定或跨部门复杂任务

## 支持的平台

- ✅ Claude Code
- ✅ OpenClaw
- ✅ Cursor
- ✅ Windsurf
- ✅ 通用 CLI（任何支持命令执行的 AI）
- ✅ API 调用（通过 function calling）

---

## 快速安装

### 自动安装（推荐）

```bash
cd opc-team
./install.sh
```

安装脚本会自动：
1. 检测你的 AI 平台
2. 检查 Python 环境
3. 安装依赖
4. 初始化配置
5. 创建数据目录
6. 设置环境变量

### 手动安装

```bash
# 1. 创建数据目录
mkdir -p data/{tasks,decisions,risks,memory,logs,agents,assignments,dashboard}

# 2. 初始化配置
python3 tools/config.py init

# 3. 初始化记忆系统
python3 tools/memory_sync.py init

# 4. 初始化 agent 注册表
python3 tools/agent_ops.py init

# 5. 测试安装
python3 tools/task_flow.py create --title "测试" --ceo-input "测试安装"
```

---

## 平台特定配置

### 1. Claude Code

**安装位置**：`~/.claude/skills/opc-team/`

**安装步骤**：
```bash
./install.sh -p claude_code
```

**使用方式**：
- 在 Claude Code 中直接下达自然语言指令
- Claude 会自动加载 SKILL.md 并执行

**验证**：
```bash
# 在 Claude Code 中
评估知识付费可行性
```

---

### 2. OpenClaw

**安装位置**：`~/.openclaw/workspace-{agent}/skills/opc-team/`

**安装步骤**：
```bash
./install.sh -p openclaw -a <agent-id>
# 例如: ./install.sh -p openclaw -a default
```

**使用方式**：
- OpenClaw 会自动加载 skills 目录下的 SKILL.md
- 直接下达指令即可

**验证**：
```bash
# 在 OpenClaw 中
评估知识付费可行性
```

---

### 3. Cursor

**安装位置**：项目根目录的 `.cursorrules`

**安装步骤**：
```bash
cd your-project
cp /path/to/opc-team/SKILL.md .cursorrules
# 或者
./install.sh -p cursor
```

**使用方式**：
- Cursor 会自动加载 `.cursorrules`
- 在 Composer 中说"用 opc-team 评估"

**验证**：
```bash
# 在 Cursor Composer 中
用 opc-team 评估知识付费可行性
```

**注意事项**：
- Cursor 的命令执行需要用户确认
- 建议在 Settings 中启用 "Auto-approve safe commands"

---

### 4. Windsurf

**安装位置**：项目根目录的 `.windsurfrules`

**安装步骤**：
```bash
cd your-project
cp /path/to/opc-team/SKILL.md .windsurfrules
# 或者
./install.sh -p windsurf
```

**使用方式**：
- Windsurf 会自动加载 `.windsurfrules`
- 直接下达指令即可

**验证**：
```bash
# 在 Windsurf 中
评估知识付费可行性
```

---

### 5. 通用 CLI（任何 AI）

**适用场景**：
- 使用 API 调用 Claude/GPT/其他模型
- 自建 AI 工具
- 不支持 skill 加载的平台

**安装步骤**：
```bash
./install.sh -p generic
```

**使用方式**：
1. 将 `SKILL.md` 的内容作为 system prompt 传给 AI
2. 确保 AI 有权限执行 `python3 tools/*.py` 命令
3. 下达指令

**示例（Python API 调用）**：
```python
import anthropic

# 读取 SKILL.md
with open("SKILL.md", "r") as f:
    skill_content = f.read()

client = anthropic.Anthropic(api_key="your-api-key")

message = client.messages.create(
    model="claude-3-5-sonnet-20241022",
    max_tokens=4096,
    system=skill_content,  # 将 SKILL.md 作为 system prompt
    messages=[
        {"role": "user", "content": "评估知识付费可行性"}
    ]
)

print(message.content)
```

**多 agent 自定义模型路由**：
```bash
# 默认继承宿主平台模型
python3 tools/agent_ops.py set-default-model --source platform_default

# 让 CEO 主 agent 走 Anthropic
python3 tools/agent_ops.py set-model \
  --agent-id ceo \
  --source custom_api \
  --provider anthropic \
  --model claude-sonnet-4-5 \
  --api-key-env ANTHROPIC_API_KEY

# 仅让策略官走自定义 API 模型
python3 tools/agent_ops.py set-model \
  --agent-id strategist \
  --source custom_api \
  --provider openai \
  --model gpt-4.1 \
  --api-key-env OPENAI_API_KEY

> **凭证安全**：API 凭证只通过 --api-key-env 引用环境变量名，不要把 `{"Authorization": "Bearer sk-..."}` 这类凭证写进自定义 headers，避免明文落进配置文件。

# 由 CEO 主 agent 派发 sub-agent 任务
python3 tools/agent_ops.py dispatch \
  --from-agent ceo \
  --to-agent strategist \
  --title "输出三套策略方案" \
  --brief "给出方案、风险和收敛建议" \
  --task-id T001 \
  --task-title "主任务标题" \
  --auto-start

# 启动本地看板
python3 tools/dashboard.py serve
```

> **安全提示**：看板无任何认证，Host/Origin 校验只是防浏览器跨站的纵深兜底。务必将 dashboard.host 保持回环地址（127.0.0.1/localhost/::1），不要绑定 0.0.0.0 或局域网地址，否则同网段任何机器都能调用全部写接口（建任务、改状态、改模型路由）。确需远程访问时，serve 需显式加 `--allow-remote`，并自行在前面挡一层认证（如反向代理 + Basic Auth）。

---

### 6. API 调用（Function Calling）

**适用场景**：
- 使用 OpenAI / Anthropic / 其他支持 function calling 的 API
- 需要更严格的工具调用控制

**安装步骤**：
```bash
./install.sh -p api
# 或指定角色 pack
./install.sh -p api -k enterprise
```

**Function Schema**：
参考 `adapters/api.json`，包含所有 CLI 工具的 function 定义。

**角色导出文件**：
- default pack：`output/integrations/api/agent-catalog.json`
- 自定义 pack：`output/integrations/<pack>/api/agent-catalog.json`
- 同目录还会生成 `routing-map.json` 和 `SYSTEM_PROMPT.md`

**示例（Anthropic Tool Use）**：

`adapters/api.json` 是一个包装对象，结构为 `{"name", "description", "version", "tools": [...], "risk_levels", "task_levels"}`。
工具定义在 `tools` 字段里，使用 Anthropic tools 格式（每个工具含 `name` / `description` / `input_schema`），可直接传给 Anthropic API：

```python
import json
import subprocess

import anthropic

# 读取 schema：api.json 是包装对象，工具列表在 "tools" 字段
with open("adapters/api.json", "r") as f:
    schema = json.load(f)

client = anthropic.Anthropic()

response = client.messages.create(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    system="你是 OPC Team 的 COO 魏明远...",
    tools=schema["tools"],
    messages=[
        {"role": "user", "content": "评估知识付费可行性"}
    ]
)

# 处理 tool use
for block in response.content:
    if block.type == "tool_use":
        # block.name 形如 task_create / task_assess / decision_create
        # block.input 是参数 dict，按映射执行对应的 CLI 工具
        if block.name == "task_create":
            subprocess.run([
                "python3", "tools/task_flow.py", "create",
                "--title", block.input["title"],
                "--ceo-input", block.input["ceo_input"]
            ])
```

如果使用 OpenAI 系 API，需要把每个工具的 `input_schema` 改名为 `parameters` 再传给 `tools=[{"type": "function", "function": {...}}]`。

---

## 配置文件说明

### config.json

字段说明：`storage.backend` 可选 `file` / `sqlite`；`features.readonly_mode` 为只读模式（仅查询，不修改）。示例为合法 JSON，可直接复制：

```json
{
  "version": "4.8.1",
  "platform": "generic",
  "paths": {
    "data_dir": "data",
    "tasks_dir": "${data_dir}/tasks",
    "assignments_dir": "${data_dir}/assignments",
    "agents_dir": "${data_dir}/agents",
    "dashboard_dir": "${data_dir}/dashboard"
  },
  "storage": {
    "backend": "file",
    "file_lock": true,
    "auto_backup": false
  },
  "features": {
    "readonly_mode": false,
    "auto_sync_memory": true,
    "sla_check_enabled": true,
    "risk_alert_threshold": 3
  },
  "ai_platform": {
    "name": "generic",
    "tool_prefix": "python3 tools/",
    "supports_bash": true,
    "supports_function_calling": false
  },
  "agent_defaults": {
    "model": {
      "source": "platform_default"
    }
  },
  "model_catalog": {
    "custom_models": []
  },
  "dashboard": {
    "host": "127.0.0.1",
    "port": 8765,
    "refresh_seconds": 8
  },
  "orchestration": {
    "main_agent_id": "ceo",
    "agent_pack": "default",
    "default_profile": "daily",
    "dispatch_profiles": {
      "daily": {
        "sub_agent_target": 3,
        "agent_ids": ["coo", "project", "strategist"]
      },
      "important": {
        "sub_agent_target": 9,
        "agent_ids": ["coo", "project", "strategist", "redteam", "research", "product", "tech", "data", "qa"]
      },
      "full": {
        "sub_agent_target": 20,
        "agent_ids": "__all_sub_agents__"
      }
    }
  }
}
```

### 自定义配置

```bash
# 修改配置
python3 tools/config.py set storage.backend sqlite
python3 tools/config.py set features.readonly_mode true

# 查看配置
python3 tools/config.py get storage.backend

# 适配到特定平台
python3 tools/config.py adapt claude_code
```

---

## 环境变量

### OPC_HOME

指定 OPC Team 的安装目录。

```bash
export OPC_HOME="/path/to/opc-team"
export PATH="$OPC_HOME/tools:$PATH"
```

### OPC_CONFIG

指定配置文件路径（默认：`$OPC_HOME/config.json`）。

```bash
export OPC_CONFIG="/custom/path/config.json"
```

---

## 权限要求

### 文件系统权限

- 读取：`SKILL.md`, `config.json`
- 写入：`data/` 目录下的所有文件
- 执行：`tools/*.py` 脚本

### 命令执行权限

不同平台的命令执行权限不同：

| 平台 | 权限模型 | 说明 |
|------|---------|------|
| Claude Code | 用户授权 | 首次执行需要用户批准 |
| OpenClaw | 完全控制 | Agent 可直接执行 |
| Cursor | 用户确认 | 每次执行需要确认 |
| Windsurf | 用户确认 | 每次执行需要确认 |
| API 调用 | 取决于实现 | 需要自行实现工具调用 |

---

## 故障排查

### 问题1：找不到 Python

**症状**：
```
python3: command not found
```

**解决方案**：
```bash
# macOS
brew install python3

# Ubuntu/Debian
sudo apt-get install python3

# Windows
# 从 python.org 下载安装
```

### 问题2：文件锁失败（Windows）

**症状**：
```
ModuleNotFoundError: No module named 'fcntl'
```

**解决方案**：
```bash
pip install filelock
```

### 问题3：权限被拒绝

**症状**：
```
Permission denied: data/tasks/T001.json
```

**解决方案**：
```bash
chmod -R 755 data/
```

### 问题4：配置文件未找到

**症状**：
```
FileNotFoundError: config.json
```

**解决方案**：
```bash
python3 tools/config.py init
```

### 问题5：AI 不执行命令

**症状**：
AI 说"我会调用工具"，但实际没有执行。

**解决方案**：
- 检查 AI 平台是否支持命令执行
- 检查权限设置
- 尝试手动执行命令验证
- 查看 `data/logs/{date}.log` 日志

---

## 高级配置

### 使用 SQLite 存储

```bash
# 修改配置
python3 tools/config.py set storage.backend sqlite

# 重新初始化
python3 tools/config.py init
```

### 启用只读模式

```bash
python3 tools/config.py set features.readonly_mode true
```

只读模式下，所有写操作会被拒绝，仅支持查询。

### 启用自动备份

```bash
python3 tools/config.py set storage.auto_backup true
```

每次修改文件时会自动创建备份（`.bak` 文件）。

---

## 迁移指南

### 从 v3.0.0 迁移到 v4.0.0

v3.0.0 是纯文档版本，没有数据需要迁移。直接安装 v4.0.0 即可。

### 数据备份

当前版本还没有内置 `import/export` 子命令，直接备份 `data/` 目录即可：

```bash
mkdir -p backup
cp -R data backup/data
```

---

## 团队部署

### 多用户环境

每个用户独立安装：

```bash
# 用户 A
cd ~/opc-team-a
./install.sh

# 用户 B
cd ~/opc-team-b
./install.sh
```

### 共享数据目录

```bash
# 设置共享目录
export OPC_HOME="/shared/opc-team"

# 所有用户使用相同配置
python3 tools/config.py set paths.data_dir "/shared/opc-team/data"
```

**注意**：共享模式需要文件锁支持，避免并发冲突。

---

## 性能优化

### 减少日志写入

```bash
python3 tools/config.py set features.log_level error
```

### 禁用 SLA 检查

```bash
python3 tools/config.py set features.sla_check_enabled false
```

### 使用 SQLite 存储

SQLite 在大量任务时性能更好：

```bash
python3 tools/config.py set storage.backend sqlite
```

---

## 安全建议

1. **不要在公共仓库中提交 `data/` 目录**
   ```bash
   echo "data/" >> .gitignore
   ```

2. **定期备份数据**
   ```bash
   tar -czf opc-backup-$(date +%Y%m%d).tar.gz data/
   ```

3. **限制文件权限**
   ```bash
   chmod 700 data/
   ```

4. **使用环境变量存储敏感配置**
   ```bash
   export OPC_API_KEY="your-secret-key"
   ```

---

## 获取帮助

- 查看日志：`cat data/logs/$(date +%Y-%m-%d).log`
- 查看配置：`python3 tools/config.py info`
- 运行测试：`./install.sh -t`
- 提交 Issue：https://github.com/HeiGeAi/opc-team/issues
