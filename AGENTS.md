# AGENTS.md — AI 编程工具在本项目的作业规范

本文件约束所有在本仓库写代码的 AI 工具。目标：产出**可验证、可回滚、不破坏既有测试**的小步改动。

## 项目速览

- 技术栈：Python 3.10+ + FastAPI（`app_prod.py`，端口 8000）+ SQLite + 工具注册表（`src/my_agent/tools/`）+ DSH 状态机（`src/my_agent/dsh_state_machine.py`）+ A2A 接口 + `web/` 页面。
- 入口：`app_prod.py`；核心引擎：`src/my_agent/core/engine.py`；测试：`tests/`。
- Python 解释器：`.venv\Scripts\python.exe`（Windows PowerShell）。

## 常用命令

```powershell
# 起服务
& .venv\Scripts\python.exe -m uvicorn app_prod:app --host 127.0.0.1 --port 8000

# 健康/就绪检查
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/ready

# 跑测试（按改动范围选文件）
& .venv\Scripts\python.exe -m pytest tests\test_xxx.py -q
```

## AI 作业流程（每次改代码都按这个来）

1. **先读再改**：读目标文件、相邻模块、对应测试和 `git status`；修 bug 先定位根因，不猜。
2. **先计划后动手**：超过 2 个文件或 10 分钟的改动，先给 3–5 步计划和风险点；范围不清就停下来问。
3. **先复现/先写测试**：能写回归测试的先写失败测试（或先跑现有测试拿基线），再改实现；修完再跑同一测试。
4. **小步提交**：一次只解决一件事；禁止顺手重构、批量格式化、改无关文件。
5. **用真实输出验收**：贴出实际运行的测试/接口输出，没跑过的不许说"已通过"。
6. **交付清单**：汇报改了哪些文件、为什么、跑了什么命令、结果如何、剩余风险。

## 硬性禁区

- 禁止读取、打印、修改、提交 `.env`、`.env.bak*`、任何密钥/Token；配置只改 `.env.example` 或文档。
- 禁止提交 `*.db`、`*.log`、运行产物；禁止修改或删除本次任务之外的文件；禁止 `git push`（除非用户明确要求）。
- `git add` 必须写明确路径，禁止 `git add -A` / `git add .`；提交信息用 `type(scope): 原因`。
- 涉及覆盖数据、重启服务、变更数据库结构前先备份并说明影响。

## 已知基线

- 之前两仓库基线已打标签 `baseline-20261215`（各 12 个本地提交，未 push）。新增失败必须先核对是否既有问题。