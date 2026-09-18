# 项目级运行环境与 `.gsb-runtime` 契约

`<父目录>/.gsb-runtime/` 是**这批数据共用**的运行环境与一次性脚本，不属于 skill 本体，
也不进任何一次产物提交。它存在的原因是：同一批题来自同一个源项目，装依赖、造演示数据、
起服务这些事只该做一次，而且录屏要看到同样的画面。

## 目录里有什么

| 路径 | 作用 | 谁在用 |
|---|---|---|
| `venv/` | 后端依赖的解释器，`serve_cmd` 里直接引用绝对路径 | 所有侧 |
| `baseline/` | 基准快照：`frontend/package.json`、`frontend/package-lock.json`、后端 requirements | `setup_cmd` 里比对，决定要不要重装 |
| `frontend-seed/node_modules/` | 预装好的前端依赖，用 `cp -Rc` 硬链接进工作区，省掉每次 `npm install` | `setup_cmd` |
| `seed_demo.py` | 录屏用的演示数据：SQLite 库 + 若干项目 + 就绪状态的数据体 | `setup_cmd` |
| `make_plans*.py` | 生成各任务目录的 `verify/recording-plan.json` | 出题后、录屏前 |
| `pip-install.log` / `npm-install.log` | 上面的安装日志 | 排查 |

## 几条硬约定

1. **只写被 `.gitignore` 覆盖的路径**（`backend/data/`、`*.db`、`node_modules/`）。
   `seed_demo.py` 与 `setup_cmd` 都不许碰被测代码，否则产物快照会带上不该有的文件。
2. **`setup_cmd` 在提交推送之后跑**，依赖与构建产物不会进产物 commit，见
   [artifact-and-push.md](artifact-and-push.md)。
3. **演示数据是两侧共用的同一份**：录屏方案要保证 A、B 看到的项目、数据体、账号一致，
   否则对比不成立。缺字段（例如后端不回传采样率）在浏览器层补齐，补齐动作写在
   `recording-plan.json` 的注释里。
4. **方案文件里的 `steps` 要容错**：一侧没做某个入口时用 `click_if_present` 这类写法，
   不要让整段演示因为点不到就录废。
5. **这些脚本不受 skill 版本管理**：`C.skill_fingerprint()` 只算 `scripts/*.py`，
   不带 `.gsb-runtime`。批量跑之前自己确认它们和当前 skill 的口径一致。

## 与 skill 的关系

通用能力应该回收进 skill，不要长期留在 `.gsb-runtime`：

| 曾经只在 `.gsb-runtime` 的能力 | 现在的落点 |
|---|---|
| `.terminal` 文档开窗绕开 Apple 事件授权 | `gsb_recorder.py --window-mode document`（默认 auto 自动退回） |
| 按 shell 后代停服务、保留 shell 让窗口自关 | `gsb_recorder.stop_service(..., shell_pid=...)` |
| 生成 `recording-plan.json` | 仍是项目级脚本；skill 只校验方案字段 |

新增这类脚本时，先把通用部分并进 `scripts/`，再在项目里留一层薄封装。
